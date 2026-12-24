import calendar as cal_mod
import re
from datetime import date, datetime, time, timedelta
from collections import defaultdict
from django.db.models import Q
from django.utils import timezone
from django.conf import settings
from apps.employees.models import EmployeeProfile, EmploymentHistory
from apps.branches.models import Branch, OfficeSchedule, Holiday
from apps.attendance.models import (
    Attendance,
    AttendanceActivityLog,
    AttendanceAuditLog,
    AttendanceCorrectionRequest,
    AttendancePolicy,
    ForgotCheckoutRequest,
)
from apps.leave.models import LeaveRequest, LeaveType, LeaveBalance
from apps.attendance.schedule_utils import (
    compute_leave_day_weight,
    filter_employees_by_canonical_branch,
    get_branch_schedule,
    is_check_in_late,
    parse_shift_times,
    parse_time_from_string,
    resolve_employee_holiday,
)

_EXIT_STATUS_VALUES = {'resigned', 'terminated'}
_ACTIVE_STATUS_VALUES = {'active', 'probation', 'on leave', 'on_leave', 'suspended'}
_AUTO_CLOSE_MARKER_RE = re.compile(r'\[?\bauto[- ]closed\b', re.IGNORECASE)
_CHECKOUT_AUDIT_ACTIONS = {'correction', 'forgot_checkout', 'update', 'override', 'admin_edit'}
_NON_CHECKOUT_AUDIT_ACTIONS = {'ot_approve', 'ot_reject', 'time_check_flag', 'time_check_approved'}


def _present_between(start, end):
    """Profile ids with attendance in the period. For pk__in: a join would multiply every employee by every attendance day."""
    return Attendance.objects.filter(
        Q(shift_date__gte=start, shift_date__lte=end) | Q(shift_date__isnull=True, date__gte=start, date__lte=end)
    ).values('employee_id')


def classify_attendance_expiry(att):
    """
    Classifies an Attendance record's expiry state using structured evidence only:
    - 'active': is_expired is False
    - 'ambiguous_expired': is_expired is True (current schema lacks structured
      retention-only or invalidation provenance; neither free-text notes nor
      record age + expired_at is sufficient proof)
    """
    if not getattr(att, 'is_expired', False):
        return 'active'
    return 'ambiguous_expired'


def classify_day_attendance_evidence(day_attendances):
    """
    Partitions a day's Attendance records into usable (non-expired) and
    unavailable/ambiguous-expired lists.
    """
    usable = []
    ambiguous_expired = []
    for att in (day_attendances or []):
        if classify_attendance_expiry(att) == 'active':
            usable.append(att)
        else:
            ambiguous_expired.append(att)
    return {
        'usable': usable,
        'invalidated': [],
        'ambiguous_expired': ambiguous_expired,
    }


def _build_coverage_map(employee_ids, start_date, end_date):
    """
    Bulk-loads employee/date-scoped AttendanceCoverageRecord in 1 bounded query.
    Returns dict keyed by (employee_id, date) -> {'state', 'source', 'pre_purge_status'}.
    """
    if not employee_ids:
        return {}
    from apps.attendance.models import AttendanceCoverageRecord
    recs = AttendanceCoverageRecord.objects.filter(
        employee_id__in=employee_ids,
        date__gte=start_date,
        date__lte=end_date,
    ).values('employee_id', 'date', 'coverage_state', 'attestation_source', 'pre_purge_status')
    return {
        (r['employee_id'], r['date']): {
            'state': r['coverage_state'],
            'source': r['attestation_source'],
            'pre_purge_status': r['pre_purge_status'],
        }
        for r in recs
    }


def _build_missing_history_context(employee_ids, start_date, end_date, attendances=None):
    """
    Bulk-loads employee-scoped AttendanceActivityLog(action='check_in') metadata in 1 query,
    excluding dates already explained by offline/overnight Attendance records synced/created
    on that date for an earlier attendance.date.
    Never infers completeness or deletion from unrelated employees/branches.
    """
    if not employee_ids:
        return {'activity_dates': set()}

    start_dt = timezone.make_aware(datetime.combine(start_date, time.min), BD_TZ)
    end_dt = timezone.make_aware(datetime.combine(end_date + timedelta(days=1), time.min), BD_TZ)

    explained_upload_dates = set()
    for a in (attendances or []):
        emp_id = getattr(a, 'employee_id', None)
        if emp_id is None:
            continue
        for ts_field in ('synced_at', 'created_at', 'check_out_time'):
            ts_val = getattr(a, ts_field, None)
            if ts_val is not None:
                local_d = timezone.localtime(ts_val, BD_TZ).date() if timezone.is_aware(ts_val) else ts_val.date()
                explained_upload_dates.add((emp_id, local_d))

    activity_dates = set()
    for emp_id, ts in AttendanceActivityLog.objects.filter(
        employee_id__in=employee_ids,
        timestamp__gte=start_dt,
        timestamp__lt=end_dt,
        action='check_in',
    ).values_list('employee_id', 'timestamp'):
        local_d = timezone.localtime(ts, BD_TZ).date() if timezone.is_aware(ts) else ts.date()
        if (emp_id, local_d) not in explained_upload_dates:
            activity_dates.add((emp_id, local_d))

    if activity_dates:
        from django.db.models import Q
        act_emp_ids = {emp_id for emp_id, _ in activity_dates}
        for emp_id, synced_at, co_time, created_at in Attendance.objects.filter(
            employee_id__in=act_emp_ids,
        ).filter(
            Q(synced_at__gte=start_dt, synced_at__lt=end_dt)
            | Q(check_out_time__gte=start_dt, check_out_time__lt=end_dt)
            | Q(created_at__gte=start_dt, created_at__lt=end_dt)
        ).values_list('employee_id', 'synced_at', 'check_out_time', 'created_at'):
            for ts_val in (synced_at, co_time, created_at):
                if ts_val is not None:
                    local_d = timezone.localtime(ts_val, BD_TZ).date() if timezone.is_aware(ts_val) else ts_val.date()
                    activity_dates.discard((emp_id, local_d))

    return {'activity_dates': activity_dates}


def _resolve_joined_date(employee):
    joined_date = getattr(employee, 'joined_date', None)
    if not joined_date and getattr(employee, 'master_employee', None):
        joined_date = getattr(employee.master_employee, 'joined_date', None)
    return joined_date


def _resolve_master_id(employee):
    mid = getattr(employee, 'master_employee_id', None)
    if mid is not None:
        return mid
    master = getattr(employee, 'master_employee', None)
    return getattr(master, 'id', None)


def build_employment_eligibility_map(employees):
    """
    Bulk-loads EmploymentHistory status transitions in 1 query and builds
    per-employee employment intervals [(start_date, end_date_or_None), ...].
    Never invents missing exit dates or reconstructs history from today's is_active.
    """
    master_ids = []
    for emp in employees:
        mid = _resolve_master_id(emp)
        if mid is not None:
            master_ids.append(mid)

    history_by_master = defaultdict(list)
    if master_ids:
        rows = (
            EmploymentHistory.objects.filter(
                employee_id__in=set(master_ids),
                field_changed='status',
            )
            .values_list('employee_id', 'new_value', 'effective_date')
            .order_by('effective_date', 'created_at', 'id')
        )
        for emp_id, new_val, eff_date in rows:
            history_by_master[emp_id].append((new_val, eff_date))

    elig_map = {}
    for emp in employees:
        joined_date = _resolve_joined_date(emp)
        mid = _resolve_master_id(emp)
        master = getattr(emp, 'master_employee', None)
        master_status = (getattr(master, 'status', None) or '').strip().lower() if master else ''
        transitions = history_by_master.get(mid, []) if mid is not None else []

        unresolved = joined_date is None
        intervals = []
        current_start = joined_date
        uncertain_from = None
        pre_join_conflict = False
        last_exit_date = None

        def _mark_uncertain(from_date):
            nonlocal unresolved, uncertain_from
            unresolved = True
            if from_date is not None:
                uncertain_from = from_date if uncertain_from is None else min(uncertain_from, from_date)

        for new_val, eff_date in transitions:
            norm = (new_val or '').strip().lower()
            if not eff_date:
                _mark_uncertain(joined_date)
                continue
            if joined_date and eff_date < joined_date:
                pre_join_conflict = True
                _mark_uncertain(eff_date)
                continue
            if norm in _EXIT_STATUS_VALUES:
                if current_start is not None:
                    if eff_date >= current_start:
                        intervals.append((current_start, eff_date))
                        last_exit_date = eff_date
                    else:
                        _mark_uncertain(eff_date)
                    current_start = None
                else:
                    _mark_uncertain(last_exit_date + timedelta(days=1) if last_exit_date else eff_date)
            elif norm in _ACTIVE_STATUS_VALUES:
                if current_start is None:
                    current_start = eff_date

        if current_start is not None:
            if master_status in _EXIT_STATUS_VALUES:
                # Resigned/terminated without documented exit: do not invent exit date.
                _mark_uncertain(current_start)
            else:
                intervals.append((current_start, None))

        elig_map[emp.id] = {
            'joined_date': joined_date,
            'intervals': intervals,
            'unresolved': unresolved,
            'uncertain_from': uncertain_from,
            'pre_join_conflict': pre_join_conflict,
        }
    return elig_map


def is_date_employed(target_date, employee, eligibility=None):
    """
    Shared eligibility rule:
    - Pre-joining (< joined_date) and post-last-working-day dates are Not Applicable (False, False).
    - Respects documented rejoining intervals.
    - Genuinely uncertain dates return (False, True) so they never become Absent.
    - Returns (is_employed: bool, date_unresolved: bool).
    """
    if eligibility is not None:
        joined_date = eligibility['joined_date']
        intervals = eligibility['intervals']
        unresolved = eligibility['unresolved']
        uncertain_from = eligibility.get('uncertain_from')
        pre_join_conflict = eligibility.get('pre_join_conflict', False)

        if joined_date is None:
            return False, True
        if joined_date and target_date < joined_date and not pre_join_conflict:
            return False, False
        for start_d, end_d in intervals:
            if target_date >= start_d and (end_d is None or target_date <= end_d):
                return True, False
        if unresolved and (uncertain_from is None or target_date >= uncertain_from):
            return False, True
        return False, False

    joined_date = _resolve_joined_date(employee)
    if joined_date and target_date < joined_date:
        return False, False
    if joined_date is None:
        return False, True
    return True, False

class OptimizedSchedule:
    def __init__(self, employee, policies_by_branch=None, global_policy=None):
        self.employee = employee
        self.office_start_time = time(9, 0)
        self.office_end_time = time(18, 0)
        self.late_after_minutes = 15
        self.early_checkout_before_minutes = 30
        self.overtime_after_minutes = 0
        self.working_days = ['saturday', 'sunday', 'monday', 'tuesday', 'wednesday', 'thursday']
        self.has_branch_working_days = False
        
        from apps.attendance.schedule_utils import _get_canonical_branch, _get_canonical_branch_id
        branch = _get_canonical_branch(employee)
        branch_schedule = None
        if branch:
            try:
                branch_schedule = branch.schedule
            except Exception:
                pass
                
        if branch_schedule:
            self.office_start_time = branch_schedule.office_start_time
            self.office_end_time = branch_schedule.office_end_time
            if isinstance(self.office_start_time, str):
                self.office_start_time = parse_time_from_string(self.office_start_time)
            if isinstance(self.office_end_time, str):
                self.office_end_time = parse_time_from_string(self.office_end_time)
            self.late_after_minutes = branch_schedule.late_after_minutes
            self.early_checkout_before_minutes = branch_schedule.early_checkout_before_minutes
            self.overtime_after_minutes = branch_schedule.overtime_after_minutes
            if branch_schedule.working_days:
                self.working_days = branch_schedule.working_days
                self.has_branch_working_days = True
            
        master_employee = getattr(employee, 'master_employee', None)
        if master_employee and master_employee.shift:
            s_time, e_time = parse_shift_times(master_employee.shift)
            if s_time is not None:
                self.office_start_time = s_time
            if e_time is not None:
                self.office_end_time = e_time

        branch_id = _get_canonical_branch_id(employee)
        if policies_by_branch is not None:
            policy = policies_by_branch.get(branch_id, global_policy)
        else:
            try:
                from apps.attendance.models import AttendancePolicy
                policy = AttendancePolicy.objects.filter(branch_id=branch_id).first() if branch_id else None
                if not policy:
                    policy = AttendancePolicy.objects.filter(branch__isnull=True).first()
            except Exception:
                policy = None
        if policy:
            self.late_after_minutes = policy.late_grace_minutes

    def get_late_threshold(self):
        start = datetime.combine(datetime.today(), self.office_start_time)
        return (start + timedelta(minutes=self.late_after_minutes)).time()

    def get_early_checkout_threshold(self):
        end = datetime.combine(datetime.today(), self.office_end_time)
        return (end - timedelta(minutes=self.early_checkout_before_minutes)).time()

def is_employee_holiday_optimized(employee, target_date, schedule, branch_holidays=None, global_holidays=None):
    return resolve_employee_holiday(
        employee,
        target_date,
        schedule=schedule,
        branch_holidays=branch_holidays,
        global_holidays=global_holidays,
    )

from zoneinfo import ZoneInfo
from apps.attendance.scoping import get_scoped_employee_queryset, get_scoped_employee_or_404

BD_TZ = ZoneInfo('Asia/Dhaka')

def format_bd_timestamp(dt, with_seconds=True):
    """
    Formats datetime in Bangladesh Standard Time (UTC+6) with seconds:
    e.g. 09:34:12. Avoids deprecated timezone.utc.
    """
    if not dt:
        return ''
    import datetime as dt_mod
    if timezone.is_aware(dt):
        local_dt = timezone.localtime(dt, BD_TZ)
    else:
        local_dt = timezone.make_aware(dt, dt_mod.timezone.utc).astimezone(BD_TZ) if timezone.is_naive(dt) else dt
    if with_seconds:
        return local_dt.strftime('%I:%M:%S %p')
    return local_dt.strftime('%I:%M %p')


def format_bd_time_12h(dt, with_seconds=False):
    """
    Formats datetime in Bangladesh Standard Time (UTC+6) 12-hour format:
    e.g. 9:34A, 3:56P, 12:05P.
    """
    if not dt:
        return ''
    import datetime as dt_mod
    if timezone.is_aware(dt):
        local_dt = timezone.localtime(dt, BD_TZ)
    else:
        local_dt = timezone.make_aware(dt, dt_mod.timezone.utc).astimezone(BD_TZ) if timezone.is_naive(dt) else dt
    hour = str(int(local_dt.strftime('%I')))
    minute = local_dt.strftime('%M')
    sec = local_dt.strftime('%S')
    ampm = 'A' if local_dt.strftime('%p').upper() == 'AM' else 'P'
    if with_seconds:
        return f"{hour}:{minute}:{sec}{ampm}"
    return f"{hour}:{minute}{ampm}"


def _times_match(t1, t2, tolerance_seconds=60):
    """Returns True when two datetimes represent the same instant within tolerance."""
    if t1 is None or t2 is None:
        return False
    return abs((t1 - t2).total_seconds()) <= tolerance_seconds


def build_checkout_provenance_map(attendances):
    """
    Bulk-loads authorized correction, forgot-checkout, and audit evidence in at most
    3 bounded queries for closed check-in sessions.
    """
    closed_sessions = [
        a
        for a in (attendances or [])
        if getattr(a, 'id', None)
        and getattr(a, 'attendance_type', None) == 'check_in'
        and getattr(a, 'check_out_time', None) is not None
    ]
    if not closed_sessions:
        return {}

    target_ids = list(dict.fromkeys(a.id for a in closed_sessions))
    auto_closed_ids = list(dict.fromkeys(
        a.id for a in closed_sessions
        if _AUTO_CLOSE_MARKER_RE.search(getattr(a, 'note', None) or '')
    ))

    provenance_map = defaultdict(lambda: {
        'corrections': [],
        'forgot_checkouts': [],
        'audit_logs': [],
        'checkout_locations': [],
    })

    from django.db.models import CharField, DateTimeField, F, IntegerField, Value
    from apps.attendance.models import AttendanceLocation

    # Chunk in batches of 500 for portable SQLite/Postgres IN-clause bounds
    for i in range(0, len(auto_closed_ids), 500):
        ac_chunk = auto_closed_ids[i:i + 500]
        for loc in (
            AttendanceLocation.objects.filter(
                attendance_id__in=ac_chunk,
                event='check_out',
            )
            .only('id', 'attendance_id', 'event', 'client_event_time', 'timestamp', 'synced_at')
        ):
            provenance_map[loc.attendance_id]['checkout_locations'].append(loc)

        for row in (
            AttendanceAuditLog.objects.filter(attendance_id__in=ac_chunk)
            .values('id', 'attendance_id', 'action', 'old_check_out_time', 'new_check_out_time', 'reason', 'changed_by_id', 'timestamp')
            .order_by('timestamp', 'id')
        ):
            provenance_map[row['attendance_id']]['audit_logs'].append(row)

    for i in range(0, len(target_ids), 500):
        chunk = target_ids[i:i + 500]
        corr_qs = (
            AttendanceCorrectionRequest.objects.filter(
                attendance_id__in=chunk,
                status='approved',
            )
            .annotate(
                source_kind=Value('correction', output_field=CharField()),
                actor1_id=F('reviewed_by_id'),
                actor2_id=Value(None, output_field=IntegerField()),
                rev_at=F('reviewed_at'),
            )
            .values('id', 'attendance_id', 'status', 'check_out_time', 'actor1_id', 'actor2_id', 'rev_at', 'requested_at', 'source_kind')
            .order_by()
        )
        fc_qs = (
            ForgotCheckoutRequest.objects.filter(
                attendance_id__in=chunk,
                status='approved',
            )
            .annotate(
                source_kind=Value('forgot_checkout', output_field=CharField()),
                actor1_id=F('reviewed_by_hr_id'),
                actor2_id=F('reviewed_by_manager_id'),
                rev_at=Value(None, output_field=DateTimeField()),
            )
            .values('id', 'attendance_id', 'status', 'check_out_time', 'actor1_id', 'actor2_id', 'rev_at', 'requested_at', 'source_kind')
            .order_by()
        )
        for row in corr_qs.union(fc_qs, all=True):
            if row['source_kind'] == 'correction':
                provenance_map[row['attendance_id']]['corrections'].append({
                    'id': row['id'],
                    'attendance_id': row['attendance_id'],
                    'status': row['status'],
                    'check_out_time': row['check_out_time'],
                    'reviewed_by_id': row['actor1_id'],
                    'reviewed_at': row['rev_at'],
                    'requested_at': row['requested_at'],
                })
            else:
                provenance_map[row['attendance_id']]['forgot_checkouts'].append({
                    'id': row['id'],
                    'attendance_id': row['attendance_id'],
                    'status': row['status'],
                    'check_out_time': row['check_out_time'],
                    'reviewed_by_hr_id': row['actor1_id'],
                    'reviewed_by_manager_id': row['actor2_id'],
                    'requested_at': row['requested_at'],
                })

    return dict(provenance_map)


def _normalize_checkout_evidence(session, evidence, co_locs):
    """
    Normalizes correction, forgot-checkout, audit, and location evidence into
    canonical records with attendance_id, approval_state, actor_id, event_time,
    decision_timestamp, and recorded_at.
    """
    ev = evidence or {}
    session_id = getattr(session, 'id', None)
    auth_items = []
    audit_items = []

    for a in ev.get('audit_logs', []):
        new_co = a.get('new_check_out_time')
        if new_co is None:
            continue
        action = a.get('action')
        is_co_action = action in _CHECKOUT_AUDIT_ACTIONS or (
            action not in _NON_CHECKOUT_AUDIT_ACTIONS
            and a.get('old_check_out_time') != new_co
        )
        if not is_co_action:
            continue
        item = {
            'attendance_id': a.get('attendance_id', session_id),
            'source': 'audit',
            'ref_label': f"Audit#{a.get('id')}" if a.get('id') is not None else 'Audit',
            'action': action,
            'approval_state': 'approved',
            'actor_id': a.get('changed_by_id'),
            'event_time': new_co,
            'decision_timestamp': a.get('timestamp'),
            'recorded_at': a.get('timestamp'),
        }
        auth_items.append(item)
        audit_items.append(item)

    for c in ev.get('corrections', []):
        if c.get('status', 'approved') != 'approved' or c.get('check_out_time') is None:
            continue
        auth_items.append({
            'attendance_id': c.get('attendance_id', session_id),
            'source': 'correction',
            'ref_label': f"Correction#{c.get('id')}" if c.get('id') is not None else 'Correction',
            'action': 'correction',
            'approval_state': 'approved',
            'actor_id': c.get('reviewed_by_id'),
            'event_time': c.get('check_out_time'),
            'decision_timestamp': c.get('reviewed_at'),
            'recorded_at': c.get('requested_at'),
        })

    for f in ev.get('forgot_checkouts', []):
        if f.get('status', 'approved') != 'approved' or f.get('check_out_time') is None:
            continue
        co_time = f.get('check_out_time')
        paired_ts = next(
            (
                a['decision_timestamp']
                for a in audit_items
                if a.get('action') == 'forgot_checkout'
                and a['decision_timestamp'] is not None
                and _times_match(co_time, a['event_time'])
            ),
            None,
        )
        auth_items.append({
            'attendance_id': f.get('attendance_id', session_id),
            'source': 'forgot_checkout',
            'ref_label': f"ForgotCheckout#{f.get('id')}" if f.get('id') is not None else 'ForgotCheckout',
            'action': 'forgot_checkout',
            'approval_state': 'approved',
            'actor_id': f.get('reviewed_by_hr_id') or f.get('reviewed_by_manager_id'),
            'event_time': co_time,
            'decision_timestamp': paired_ts,
            'recorded_at': f.get('requested_at'),
        })

    loc_items = []
    for l in co_locs:
        ev_time = getattr(l, 'client_event_time', None) or getattr(l, 'timestamp', None)
        rec_time = getattr(l, 'synced_at', None) or getattr(l, 'timestamp', None)
        if ev_time is None and rec_time is None:
            continue
        loc_items.append({
            'attendance_id': getattr(l, 'attendance_id', session_id),
            'source': 'location',
            'action': 'check_out',
            'approval_state': 'recorded',
            'actor_id': None,
            'event_time': ev_time or rec_time,
            'decision_timestamp': None,
            'recorded_at': rec_time or ev_time,
        })

    return auth_items, loc_items


def _ambiguous_result():
    return {
        'effective_check_out_time': None,
        'is_open': True,
        'is_auto_closed': False,
        'needs_review': True,
        'provenance': 'ambiguous',
    }


def _corrected_result(raw_co, approval_ref=None, approval_source=None):
    return {
        'effective_check_out_time': raw_co,
        'is_open': False,
        'is_auto_closed': False,
        'needs_review': False,
        'provenance': 'corrected',
        'approval_ref': approval_ref,
        'approval_source': approval_source,
    }


def resolve_session_checkout(session, evidence=None):
    """
    Shared effective-checkout decision for a single check-in Attendance session.
    Fails closed (empty effective checkout + needs_review=True) when authorization
    or chronological ordering is missing, tied, or contradicted.
    """
    raw_co = getattr(session, 'check_out_time', None)
    if raw_co is None:
        return {
            'effective_check_out_time': None,
            'is_open': True,
            'is_auto_closed': False,
            'needs_review': False,
            'provenance': 'open',
        }

    note_text = getattr(session, 'note', None) or ''
    has_auto_close_marker = bool(_AUTO_CLOSE_MARKER_RE.search(note_text))
    if not has_auto_close_marker:
        has_approved_auth = isinstance(evidence, dict) and (
            bool(evidence.get('corrections')) or bool(evidence.get('forgot_checkouts'))
        )
        if not has_approved_auth:
            return {
                'effective_check_out_time': raw_co,
                'is_open': False,
                'is_auto_closed': False,
                'needs_review': False,
                'provenance': 'genuine',
            }

    if evidence is None and getattr(session, 'pk', None) is not None:
        evidence = build_checkout_provenance_map([session]).get(session.id, {})

    if isinstance(evidence, dict) and 'checkout_locations' in evidence:
        co_locs = evidence['checkout_locations']
    elif getattr(session, 'pk', None) is not None and hasattr(session, 'locations'):
        co_locs = [l for l in session.locations.all() if getattr(l, 'event', None) == 'check_out']
    else:
        co_locs = []

    auth_items, loc_items = _normalize_checkout_evidence(session, evidence, co_locs)

    if not auth_items and not loc_items:
        if 'admin override:' in note_text.lower():
            return _ambiguous_result()
        return {
            'effective_check_out_time': None,
            'is_open': True,
            'is_auto_closed': True,
            'needs_review': False,
            'provenance': 'auto_closed_only',
        }

    if auth_items:
        base_time = auth_items[0]['event_time']
        all_auth_agree = all(_times_match(base_time, item['event_time']) for item in auth_items)

        if all_auth_agree:
            target_time = base_time
            dated_ts = [item['decision_timestamp'] for item in auth_items if item['decision_timestamp'] is not None]
            max_auth_ts = max(dated_ts) if dated_ts else None
        else:
            if any(item['decision_timestamp'] is None for item in auth_items):
                return _ambiguous_result()
            max_auth_ts = max(item['decision_timestamp'] for item in auth_items)
            latest_items = [item for item in auth_items if item['decision_timestamp'] == max_auth_ts]
            target_time = latest_items[0]['event_time']
            if not all(_times_match(target_time, item['event_time']) for item in latest_items):
                return _ambiguous_result()

        for loc in loc_items:
            if not _times_match(loc['event_time'], target_time):
                loc_latest = max(t for t in (loc['event_time'], loc['recorded_at']) if t is not None)
                if max_auth_ts is None or max_auth_ts <= loc_latest:
                    return _ambiguous_result()

        if _times_match(raw_co, target_time):
            matching_auth = [
                item for item in auth_items
                if _times_match(target_time, item['event_time'])
            ]
            winning = next(
                (i for i in matching_auth if i.get('source') in ('correction', 'forgot_checkout')),
                matching_auth[0] if matching_auth else None,
            )
            return _corrected_result(
                raw_co,
                approval_ref=winning.get('ref_label') if winning else None,
                approval_source=winning.get('source') if winning else None,
            )
        return _ambiguous_result()

    # Only checkout location evidence exists alongside auto-close marker
    first_loc_time = loc_items[0]['event_time']
    if all(_times_match(first_loc_time, loc['event_time']) for loc in loc_items) and _times_match(raw_co, first_loc_time):
        return _corrected_result(raw_co)

    return _ambiguous_result()


def _merge_verified_intervals(check_in_sessions, effective_checkouts=None):
    """Return sorted, merged non-overlapping (start, end) intervals for verified completed office sessions."""
    completed = []
    for idx, s in enumerate(check_in_sessions):
        eff_co = effective_checkouts[idx] if effective_checkouts is not None else s.check_out_time
        if s.check_in_time and eff_co and eff_co > s.check_in_time:
            completed.append((s, eff_co))
    if not completed:
        return [], False

    completed.sort(key=lambda item: item[0].check_in_time)
    has_overlap = any(
        completed[i][0].check_in_time < completed[i - 1][1]
        for i in range(1, len(completed))
    )
    merged = [(completed[0][0].check_in_time, completed[0][1])]
    for s, eff_co in completed[1:]:
        prev_start, prev_end = merged[-1]
        if s.check_in_time <= prev_end:
            if eff_co > prev_end:
                merged[-1] = (prev_start, eff_co)
        else:
            merged.append((s.check_in_time, eff_co))
    return merged, (has_overlap or any(eff_co != s.check_out_time for s, eff_co in completed))


def _compute_observed_overtime_minutes(merged_intervals, schedule, employee, target_date):
    """
    Compute observed office overtime minutes once from merged verified session intervals
    intersected with [overtime_starts, +inf). Pure in-memory calculation (0 DB queries).
    """
    if not merged_intervals or not schedule or not getattr(employee, 'overtime_enabled', False):
        return 0

    end_date = target_date
    if schedule.office_end_time < schedule.office_start_time:
        end_date = target_date + timedelta(days=1)

    overtime_starts = datetime.combine(end_date, schedule.office_end_time)
    if timezone.is_aware(merged_intervals[0][0]):
        overtime_starts = timezone.make_aware(overtime_starts, BD_TZ)
    overtime_starts += timedelta(minutes=int(getattr(schedule, 'overtime_after_minutes', 0) or 0))

    total_ot_seconds = 0.0
    for start, end in merged_intervals:
        if end > overtime_starts:
            ot_start = max(start, overtime_starts)
            if end > ot_start:
                total_ot_seconds += (end - ot_start).total_seconds()
    return int(total_ot_seconds // 60)


def _sum_non_overlapping_hours(check_in_sessions, effective_checkouts=None):
    """
    Sums completed office/check-in session durations in hours, merging overlapping
    intervals so overlapping sessions are not double-counted. Open or unverified
    auto-closed sessions (effective check_out_time is None) contribute 0.
    """
    completed = []
    for idx, s in enumerate(check_in_sessions):
        eff_co = effective_checkouts[idx] if effective_checkouts is not None else s.check_out_time
        if s.check_in_time and eff_co and eff_co > s.check_in_time:
            completed.append((s, eff_co))
    if not completed:
        return 0.0

    completed.sort(key=lambda item: item[0].check_in_time)
    has_overlap = any(
        completed[i][0].check_in_time < completed[i - 1][1]
        for i in range(1, len(completed))
    )
    if not has_overlap:
        total = 0.0
        for s, eff_co in completed:
            if s.total_hours is not None and eff_co == s.check_out_time:
                total += float(s.total_hours)
            else:
                total += round((eff_co - s.check_in_time).total_seconds() / 3600.0, 2)
        return round(total, 2)

    merged, _ = _merge_verified_intervals(check_in_sessions, effective_checkouts=effective_checkouts)
    total_seconds = sum((end - start).total_seconds() for start, end in merged)
    return round(total_seconds / 3600.0, 2)

def resolve_employee_day_evidence(
    employee,
    target_date,
    day_attendances,
    schedule=None,
    is_holiday=False,
    is_on_leave=False,
    today=None,
    now=None,
    eligibility=None,
    history_unavailable=False,
    coverage=None,
):
    """
    Shared employee-day evidence resolver separating:
      - eligibility_state: 'employed' | 'not_employed' | 'unresolved'
      - schedule_state: 'future' | 'holiday' | 'approved_leave' | 'pending_shift' | 'working_day'
      - attendance_state: 'present_office' | 'present_field' | 'ambiguous_expired' | 'none'
      - coverage_state: 'complete' | 'incomplete_activity' | 'unknown'
    Returns explicit reason_code and partitioned attendance lists.
    """
    if today is None:
        today = timezone.localdate()
    if now is None and target_date == today:  # the hour matters only today
        now = timezone.localtime(timezone.now(), BD_TZ)

    classified = classify_day_attendance_evidence(day_attendances)
    usable = classified['usable']
    ambiguous_expired = classified['ambiguous_expired']
    check_in_sessions = [a for a in usable if a.attendance_type == 'check_in']
    field_visits = [a for a in usable if a.attendance_type == 'field_visit']

    is_employed, elig_unresolved = is_date_employed(target_date, employee, eligibility=eligibility)
    emp_unresolved = bool(eligibility and eligibility.get('unresolved'))

    if elig_unresolved:
        eligibility_state = 'unresolved'
    elif not is_employed:
        eligibility_state = 'not_employed'
    else:
        eligibility_state = 'employed'

    is_pending_shift = False
    if target_date == today and schedule:
        if getattr(schedule, 'office_end_time', None):
            sync_grace_minutes = int(getattr(settings, 'ATTENDANCE_SYNC_GRACE_MINUTES', 0) or 0)
            end_dt = datetime.combine(target_date, schedule.office_end_time)
            if getattr(schedule, 'office_start_time', None) and schedule.office_end_time < schedule.office_start_time:
                end_dt += timedelta(days=1)
            end_dt = timezone.make_aware(end_dt, BD_TZ) + timedelta(minutes=sync_grace_minutes)
            if now < end_dt:
                is_pending_shift = True
        elif getattr(schedule, 'office_start_time', None):
            start_dt = timezone.make_aware(datetime.combine(target_date, schedule.office_start_time), BD_TZ)
            if now < start_dt:
                is_pending_shift = True

    if target_date > today:
        schedule_state = 'future'
    elif is_holiday:
        schedule_state = 'holiday'
    elif is_on_leave:
        schedule_state = 'approved_leave'
    elif is_pending_shift:
        schedule_state = 'pending_shift'
    else:
        schedule_state = 'working_day'

    if check_in_sessions:
        attendance_state = 'present_office'
    elif field_visits:
        attendance_state = 'present_field'
    elif ambiguous_expired:
        attendance_state = 'ambiguous_expired'
    else:
        attendance_state = 'none'

    cov_state = (coverage or {}).get('state') if isinstance(coverage, dict) else None
    cov_source = (coverage or {}).get('source') if isinstance(coverage, dict) else None
    pre_purge_status = (coverage or {}).get('pre_purge_status') if isinstance(coverage, dict) else ''
    if history_unavailable:
        coverage_state = 'incomplete_activity'
        coverage_source = 'activity_log_missing_attendance'
    elif cov_state == 'purged_retained':
        if pre_purge_status == 'absent':
            coverage_state = 'complete'
            coverage_source = cov_source or 'retention_tombstone'
        else:
            coverage_state = 'purged_retained'
            coverage_source = cov_source or 'retention_tombstone'
    elif cov_state == 'incomplete_activity':
        coverage_state = 'incomplete_activity'
        coverage_source = cov_source or 'ingestion_reconciler'
    elif cov_state in ('complete', 'reconciled_late_offline'):
        coverage_state = 'complete'
        coverage_source = cov_source or 'explicit_complete'
    else:
        coverage_state = 'unknown'
        coverage_source = cov_source or 'no_coverage_ledger'

    if schedule_state == 'future':
        reason_code = 'future_date'
    elif attendance_state in ('present_office', 'present_field'):
        reason_code = 'present_with_ambiguous_expired' if ambiguous_expired else attendance_state
    elif eligibility_state == 'not_employed':
        reason_code = 'not_employed'
    elif schedule_state == 'holiday':
        reason_code = 'holiday'
    elif schedule_state == 'approved_leave':
        reason_code = 'approved_leave'
    elif eligibility_state == 'unresolved':
        reason_code = 'eligibility_unresolved'
    elif schedule_state == 'pending_shift':
        reason_code = 'shift_pending'
    elif attendance_state == 'ambiguous_expired':
        reason_code = 'expired_evidence_unavailable'
    elif coverage_state == 'incomplete_activity':
        reason_code = 'missing_attendance_for_activity'
    elif coverage_state == 'complete':
        reason_code = 'confirmed_absent'
    else:
        reason_code = 'coverage_unknown'

    return {
        'eligibility_state': eligibility_state,
        'schedule_state': schedule_state,
        'attendance_state': attendance_state,
        'coverage_state': coverage_state,
        'coverage_source': coverage_source,
        'reason_code': reason_code,
        'is_employed': is_employed,
        'elig_unresolved': elig_unresolved,
        'emp_unresolved': emp_unresolved,
        'usable': usable,
        'check_in_sessions': check_in_sessions,
        'field_visits': field_visits,
        'ambiguous_expired': ambiguous_expired,
    }


def calculate_employee_day(
    employee,
    target_date,
    day_attendances,
    schedule=None,
    is_holiday=False,
    is_on_leave=False,
    today=None,
    eligibility=None,
    checkout_provenance_map=None,
    history_unavailable=False,
    coverage=None,
    leave_days=None,
    texts=True,
):
    """
    Authoritative single employee-day calculation.
    Shared by Daily, Monthly, Individual reports, calendar statuses and exports.
    ``texts=False`` leaves the written times empty: totals over many people do not show them.
    """
    if today is None:
        today = timezone.localdate()

    ev = resolve_employee_day_evidence(
        employee,
        target_date,
        day_attendances,
        schedule=schedule,
        is_holiday=is_holiday,
        is_on_leave=is_on_leave,
        today=today,
        eligibility=eligibility,
        history_unavailable=history_unavailable,
        coverage=coverage,
    )
    check_in_sessions = ev['check_in_sessions']
    field_visits = ev['field_visits']
    ambiguous_expired_atts = ev['ambiguous_expired']
    has_check_in = len(check_in_sessions) > 0
    has_field_visit = len(field_visits) > 0
    has_any_attendance = has_check_in or has_field_visit
    is_employed = ev['is_employed']
    elig_unresolved = ev['elig_unresolved']
    emp_unresolved = ev['emp_unresolved']

    # Rule: Future dates must contribute no present, absent, leave, late, hours or field-visit totals.
    if ev['schedule_state'] == 'future':
        return {
            'date': target_date,
            'is_future': True,
            'status': 'scheduled',
            'status_display': 'Scheduled',
            'monthly_status': '—',
            'calendar_color': 'future',
            'is_present': False,
            'is_absent': False,
            'is_late': False,
            'is_on_leave': False,
            'is_holiday': is_holiday,
            'is_weekend': is_holiday,
            'present_count': 0,
            'absent_count': 0,
            'on_leave_count': 0,
            'late_count': 0,
            'field_visit_count': 0,
            'total_hours': 0.0,
            'overtime_minutes': 0,
            'first_arrival': None,
            'last_departure': None,
            'is_open_session': False,
            'is_missing_checkout': False,
            'has_leave_conflict': False,
            'eligibility_conflict': False,
            'eligibility_unresolved': False,
            'history_unavailable': False,
            'needs_review': False,
            'eligibility_state': ev['eligibility_state'],
            'schedule_state': ev['schedule_state'],
            'attendance_state': ev['attendance_state'],
            'coverage_state': ev['coverage_state'],
            'reason_code': ev['reason_code'],
            'check_in': None,
            'check_in_time': None,
            'check_out_time': None,
            'check_in_time_str': '—',
            'check_out_time_str': '—',
            'check_in_sessions': [],
            'field_visits': [],
        }

    # Non-future dates:
    # 1. Any attendance:
    # "Multiple check-ins and field visits on one date count as one present day."
    # "Field-only days count as present."
    # "Fix Individual late counts: count each employee-day once, not each session."
    # "Sum valid check-in session hours consistently."
    if has_any_attendance:
        if is_holiday:
            day_has_late = False
        else:
            from decimal import Decimal
            effective_schedule = schedule or (get_branch_schedule(employee) if check_in_sessions else None)
            effective_leave_days = leave_days
            if effective_leave_days is None and not is_on_leave:
                effective_leave_days = Decimal('0')

            first_ci = min(
                (s for s in check_in_sessions if getattr(s, 'check_in_time', None) is not None),
                key=lambda s: s.check_in_time,
                default=None,
            )
            if first_ci is not None and effective_schedule is not None:
                # Single canonical late rule (shift-date threshold + half-day leave coverage)
                day_has_late = is_check_in_late(
                    first_ci.check_in_time,
                    effective_schedule,
                    shift_date=target_date,
                    is_holiday=False,
                    is_on_leave=is_on_leave,
                    leave_days=effective_leave_days,
                    tz=BD_TZ,
                )
            elif is_on_leave and (
                effective_leave_days is None or Decimal(str(effective_leave_days)) >= Decimal('1')
            ):
                day_has_late = False
            else:
                day_has_late = any(a.status == 'late' for a in check_in_sessions)

        if checkout_provenance_map is None:
            provenance_map = build_checkout_provenance_map(check_in_sessions)
        else:
            provenance_map = checkout_provenance_map

        session_resolutions = [
            resolve_session_checkout(s, provenance_map.get(getattr(s, 'id', None), {}))
            for s in check_in_sessions
        ]
        effective_checkouts = [res['effective_check_out_time'] for res in session_resolutions]
        checkout_needs_review = any(res['needs_review'] for res in session_resolutions)
        day_needs_review = checkout_needs_review or bool(ambiguous_expired_atts)
        has_auto_closed_checkout = any(res['is_auto_closed'] for res in session_resolutions)

        has_open_office = any(eff_co is None for eff_co in effective_checkouts)
        ref_now = timezone.localtime() if has_open_office else None
        has_expired_open_office = False
        if has_open_office and ref_now.date() == today:
            from apps.attendance.schedule_utils import is_session_open_for_event
            has_expired_open_office = any(
                eff_co is None and not is_session_open_for_event(s, ref_now, employee=employee, local_today=today)
                for s, eff_co in zip(check_in_sessions, effective_checkouts)
            )
        is_missing_checkout = bool(has_open_office and (target_date < today or has_expired_open_office))
        has_leave_conflict = bool(is_on_leave)
        has_corrected_checkout = any(res['provenance'] == 'corrected' for res in session_resolutions)
        has_genuine_checkout = any(res['provenance'] == 'genuine' for res in session_resolutions)
        is_incomplete_total = bool(has_open_office or day_needs_review)

        if checkout_needs_review:
            checkout_provenance = 'ambiguous'
        elif has_auto_closed_checkout:
            checkout_provenance = 'system_closed'
        elif is_missing_checkout:
            checkout_provenance = 'missing_checkout'
        elif has_open_office:
            checkout_provenance = 'open'
        elif has_corrected_checkout:
            checkout_provenance = 'corrected'
        elif has_genuine_checkout:
            checkout_provenance = 'genuine'
        else:
            checkout_provenance = 'none'

        approval_refs = list(dict.fromkeys(
            res['approval_ref'] for res in session_resolutions if res.get('approval_ref')
        ))
        checkout_approval_ref = ", ".join(approval_refs)

        if checkout_provenance == 'ambiguous':
            checkout_provenance_display = 'Ambiguous Evidence'
        elif checkout_provenance == 'system_closed':
            checkout_provenance_display = 'System Closed'
        elif checkout_provenance == 'missing_checkout':
            checkout_provenance_display = 'Missing Checkout'
        elif checkout_provenance == 'open':
            checkout_provenance_display = 'Open Session'
        elif checkout_provenance == 'corrected':
            checkout_provenance_display = (
                f"Approved Correction ({checkout_approval_ref})"
                if checkout_approval_ref
                else 'Approved Correction'
            )
        elif checkout_provenance == 'genuine':
            checkout_provenance_display = 'Genuine Checkout'
        else:
            checkout_provenance_display = '—'

        def _build_context_tags():
            tags = []
            if checkout_needs_review:
                tags.append('Missing Checkout - Review' if is_missing_checkout else 'Ambiguous Checkout')
            elif has_auto_closed_checkout:
                tags.append('System Closed - Missing Checkout' if is_missing_checkout else 'System Closed')
            elif is_missing_checkout:
                tags.append('Missing Checkout')
            elif has_open_office:
                tags.append('Open')
            elif has_corrected_checkout:
                tags.append(
                    f"Approved Correction: {checkout_approval_ref}"
                    if checkout_approval_ref
                    else 'Approved Correction'
                )
            elif day_needs_review:
                tags.append('Review Needed')
            return tags

        def _format_status_with_context(base_label):
            tags = _build_context_tags()
            return f"{base_label} ({', '.join(tags)})" if tags else base_label

        if is_holiday:
            status = 'holiday_attendance'
            status_display = _format_status_with_context('Worked on Holiday')
            monthly_status = 'Worked on Holiday'
            calendar_color = 'green' if has_check_in else 'purple'
        elif day_has_late:
            status = 'late'
            status_display = _format_status_with_context('Late')
            monthly_status = 'Late'
            calendar_color = 'amber'
        elif has_check_in:
            first_ci = check_in_sessions[0]
            status = first_ci.status if first_ci.status in ('on_time', 'present') else 'on_time'
            base_label = 'Present' if is_missing_checkout else ('On Time' if status == 'on_time' else 'Present')
            status_display = _format_status_with_context(base_label)
            monthly_status = 'Present'
            calendar_color = 'green'
        else:
            status = 'on_time'
            status_display = _format_status_with_context('On Field')
            monthly_status = 'Field Visit'
            calendar_color = 'purple'

        # Sum non-overlapping completed office session hours and observed OT once from merged intervals
        total_hours = _sum_non_overlapping_hours(check_in_sessions, effective_checkouts=effective_checkouts)
        merged_intervals, _ = _merge_verified_intervals(check_in_sessions, effective_checkouts=effective_checkouts)
        ot_minutes = _compute_observed_overtime_minutes(merged_intervals, schedule, employee, target_date)

        # Separate office punches from field-visit timestamps: In/Out reflect office sessions only.
        office_ci_times = [s.check_in_time for s in check_in_sessions if s and s.check_in_time]
        earliest_ci = min(office_ci_times) if office_ci_times else None
        field_visit_times = [
            format_bd_timestamp(fv.check_in_time, with_seconds=True)
            for fv in field_visits
            if texts and fv and getattr(fv, 'check_in_time', None)
        ]
        field_visit_time_str = ", ".join(field_visit_times) if field_visit_times else '—'

        # Final office checkout stays empty while any office session remains open/unverified,
        # and field visit timestamps never become office checkout.
        office_co_times = [eff_co for eff_co in effective_checkouts if eff_co is not None]
        if has_open_office:
            last_completed_co = None
        else:
            last_completed_co = max(office_co_times) if office_co_times else None

        primary_ci = check_in_sessions[0] if check_in_sessions else (field_visits[0] if field_visits else None)

        in_time_str = format_bd_timestamp(earliest_ci, with_seconds=True) if texts and earliest_ci else '—'
        if has_open_office:
            out_time_str = ''
        elif texts and last_completed_co:
            out_time_str = format_bd_timestamp(last_completed_co, with_seconds=True)
        else:
            out_time_str = ''

        return {
            'date': target_date,
            'is_future': False,
            'status': status,
            'status_display': status_display,
            'monthly_status': monthly_status,
            'calendar_color': calendar_color,
            'is_present': True,
            'is_absent': False,
            'is_late': day_has_late,
            'is_on_leave': False,
            'is_holiday': is_holiday,
            'is_weekend': is_holiday,
            'present_count': 1,
            'absent_count': 0,
            'on_leave_count': 0,
            'late_count': 1 if day_has_late else 0,
            'field_visit_count': len(field_visits),
            'total_hours': total_hours,
            'overtime_minutes': ot_minutes,
            'first_arrival': earliest_ci,
            'last_departure': last_completed_co,
            'is_open_session': has_open_office,
            'is_missing_checkout': is_missing_checkout,
            'has_leave_conflict': has_leave_conflict,
            'check_in': primary_ci,
            'check_in_time': earliest_ci,
            'check_out_time': last_completed_co,
            'check_in_time_str': in_time_str,
            'check_out_time_str': out_time_str,
            'check_in_sessions': check_in_sessions,
            'field_visits': field_visits,
            'field_visit_times': field_visit_times,
            'field_visit_time_str': field_visit_time_str,
            'session_resolutions': session_resolutions,
            'checkout_provenance': checkout_provenance,
            'checkout_provenance_display': checkout_provenance_display,
            'checkout_approval_ref': checkout_approval_ref,
            'checkout_approval_refs': approval_refs,
            'has_corrected_checkout': has_corrected_checkout,
            'is_incomplete_total': is_incomplete_total,
            'eligibility_conflict': not is_employed,
            'eligibility_unresolved': elig_unresolved or emp_unresolved,
            'history_unavailable': False,
            'needs_review': day_needs_review,
            'needs_time_review': any(getattr(a, 'needs_time_review', False) for a in (check_in_sessions + field_visits)),
            'checkout_needs_review': checkout_needs_review,
            'has_auto_closed_checkout': has_auto_closed_checkout,
            'eligibility_state': ev['eligibility_state'],
            'schedule_state': ev['schedule_state'],
            'attendance_state': ev['attendance_state'],
            'coverage_state': ev['coverage_state'],
            'reason_code': ev['reason_code'],
        }


    # 2. Not employed (pre-joining, post-exit, or employment gap): Not Applicable
    # Checked before leave/absent so dates outside employment contribute no absence or denominator.
    if not is_employed and not elig_unresolved:
        return {
            'date': target_date,
            'is_future': False,
            'status': 'not_employed',
            'status_display': 'Not joined',
            'monthly_status': 'Not joined',
            'calendar_color': 'not_joined',
            'is_present': False,
            'is_absent': False,
            'is_late': False,
            'is_on_leave': False,
            'is_holiday': is_holiday,
            'is_weekend': is_holiday,
            'present_count': 0,
            'absent_count': 0,
            'on_leave_count': 0,
            'late_count': 0,
            'field_visit_count': 0,
            'total_hours': 0.0,
            'overtime_minutes': 0,
            'first_arrival': None,
            'last_departure': None,
            'is_open_session': False,
            'is_missing_checkout': False,
            'has_leave_conflict': False,
            'eligibility_conflict': False,
            'eligibility_unresolved': False,
            'history_unavailable': False,
            'needs_review': False,
            'eligibility_state': ev['eligibility_state'],
            'schedule_state': ev['schedule_state'],
            'attendance_state': ev['attendance_state'],
            'coverage_state': ev['coverage_state'],
            'reason_code': ev['reason_code'],
            'check_in': None,
            'check_in_time': None,
            'check_out_time': None,
            'check_in_time_str': '—',
            'check_out_time_str': '—',
            'check_in_sessions': [],
            'field_visits': [],
        }

    # 3. Holiday / off-day without attendance: Takes precedence over approved leave
    # "Holiday/off-day without attendance is holiday (never counted as leave or absent)."
    if is_holiday:
        return {
            'date': target_date,
            'is_future': False,
            'status': 'holiday',
            'status_display': 'Holiday',
            'monthly_status': 'Holiday',
            'calendar_color': 'gray',
            'is_present': False,
            'is_absent': False,
            'is_late': False,
            'is_on_leave': False,
            'is_holiday': True,
            'is_weekend': True,
            'present_count': 0,
            'absent_count': 0,
            'on_leave_count': 0,
            'late_count': 0,
            'field_visit_count': 0,
            'total_hours': 0.0,
            'overtime_minutes': 0,
            'first_arrival': None,
            'last_departure': None,
            'is_open_session': False,
            'is_missing_checkout': False,
            'has_leave_conflict': False,
            'history_unavailable': False,
            'needs_review': False,
            'eligibility_state': ev['eligibility_state'],
            'schedule_state': ev['schedule_state'],
            'attendance_state': ev['attendance_state'],
            'coverage_state': ev['coverage_state'],
            'reason_code': ev['reason_code'],
            'check_in': None,
            'check_in_time': None,
            'check_out_time': None,
            'check_in_time_str': '—',
            'check_out_time_str': '—',
            'check_in_sessions': [],
            'field_visits': [],
        }

    # 4. No attendance on working day: Check approved leave (only when employment is resolved)
    if is_on_leave and not elig_unresolved:
        return {
            'date': target_date,
            'is_future': False,
            'status': 'on_leave',
            'status_display': 'On Leave',
            'monthly_status': 'On Leave',
            'calendar_color': 'blue',
            'is_present': False,
            'is_absent': False,
            'is_late': False,
            'is_on_leave': True,
            'is_holiday': is_holiday,
            'is_weekend': is_holiday,
            'present_count': 0,
            'absent_count': 0,
            'on_leave_count': 1,
            'late_count': 0,
            'field_visit_count': 0,
            'total_hours': 0.0,
            'overtime_minutes': 0,
            'first_arrival': None,
            'last_departure': None,
            'is_open_session': False,
            'is_missing_checkout': False,
            'has_leave_conflict': False,
            'eligibility_conflict': False,
            'eligibility_unresolved': False,
            'history_unavailable': False,
            'needs_review': False,
            'eligibility_state': ev['eligibility_state'],
            'schedule_state': ev['schedule_state'],
            'attendance_state': ev['attendance_state'],
            'coverage_state': ev['coverage_state'],
            'reason_code': ev['reason_code'],
            'check_in': None,
            'check_in_time': None,
            'check_out_time': None,
            'check_in_time_str': '—',
            'check_out_time_str': '—',
            'check_in_sessions': [],
            'field_visits': [],
        }

    # 4. Unresolved employment boundary: explicit review-needed state, never Absent
    if elig_unresolved:
        return {
            'date': target_date,
            'is_future': False,
            'status': 'eligibility_unresolved',
            'status_display': 'Review Needed',
            'monthly_status': 'Review',
            'calendar_color': 'amber',
            'is_present': False,
            'is_absent': False,
            'is_late': False,
            'is_on_leave': False,
            'is_holiday': False,
            'is_weekend': False,
            'present_count': 0,
            'absent_count': 0,
            'on_leave_count': 0,
            'late_count': 0,
            'field_visit_count': 0,
            'total_hours': 0.0,
            'overtime_minutes': 0,
            'first_arrival': None,
            'last_departure': None,
            'is_open_session': False,
            'is_missing_checkout': False,
            'has_leave_conflict': False,
            'eligibility_conflict': False,
            'eligibility_unresolved': True,
            'history_unavailable': False,
            'needs_review': True,
            'eligibility_state': ev['eligibility_state'],
            'schedule_state': ev['schedule_state'],
            'attendance_state': ev['attendance_state'],
            'coverage_state': ev['coverage_state'],
            'reason_code': ev['reason_code'],
            'check_in': None,
            'check_in_time': None,
            'check_out_time': None,
            'check_in_time_str': '—',
            'check_out_time_str': '—',
            'check_in_sessions': [],
            'field_visits': [],
        }

    # 5. Before shift + sync grace period end: pending
    if ev['schedule_state'] == 'pending_shift':
        return {
            'date': target_date,
            'is_future': False,
            'status': 'scheduled',
            'status_display': 'Pending',
            'monthly_status': '—',
            'calendar_color': 'future',
            'is_present': False,
            'is_absent': False,
            'is_late': False,
            'is_on_leave': False,
            'is_holiday': False,
            'is_weekend': False,
            'present_count': 0,
            'absent_count': 0,
            'on_leave_count': 0,
            'late_count': 0,
            'field_visit_count': 0,
            'total_hours': 0.0,
            'overtime_minutes': 0,
            'first_arrival': None,
            'last_departure': None,
            'is_open_session': False,
            'is_missing_checkout': False,
            'has_leave_conflict': False,
            'history_unavailable': False,
            'needs_review': False,
            'eligibility_state': ev['eligibility_state'],
            'schedule_state': ev['schedule_state'],
            'attendance_state': ev['attendance_state'],
            'coverage_state': ev['coverage_state'],
            'reason_code': ev['reason_code'],
            'check_in': None,
            'check_in_time': None,
            'check_out_time': None,
            'check_in_time_str': '—',
            'check_out_time_str': '—',
            'check_in_sessions': [],
            'field_visits': [],
        }

    # 6. Unavailable / unknown-expiry / unknown-coverage attendance history: never fabricate Absent
    if ev['attendance_state'] == 'ambiguous_expired' or ev['coverage_state'] != 'complete':
        return {
            'date': target_date,
            'is_future': False,
            'status': 'history_unavailable',
            'status_display': 'History Unavailable',
            'monthly_status': 'Review',
            'calendar_color': 'amber',
            'is_present': False,
            'is_absent': False,
            'is_late': False,
            'is_on_leave': False,
            'is_holiday': False,
            'is_weekend': False,
            'present_count': 0,
            'absent_count': 0,
            'on_leave_count': 0,
            'late_count': 0,
            'field_visit_count': 0,
            'total_hours': 0.0,
            'overtime_minutes': 0,
            'first_arrival': None,
            'last_departure': None,
            'is_open_session': False,
            'is_missing_checkout': False,
            'has_leave_conflict': False,
            'eligibility_conflict': False,
            'eligibility_unresolved': False,
            'history_unavailable': True,
            'needs_review': True,
            'eligibility_state': ev['eligibility_state'],
            'schedule_state': ev['schedule_state'],
            'attendance_state': ev['attendance_state'],
            'coverage_state': ev['coverage_state'],
            'reason_code': ev['reason_code'],
            'check_in': None,
            'check_in_time': None,
            'check_out_time': None,
            'check_in_time_str': '—',
            'check_out_time_str': '—',
            'check_in_sessions': [],
            'field_visits': [],
        }

    # 7. Absent on regular working day with explicitly complete coverage
    return {
        'date': target_date,
        'is_future': False,
        'status': 'absent',
        'status_display': 'Absent',
        'monthly_status': 'Absent',
        'calendar_color': 'red',
        'is_present': False,
        'is_absent': True,
        'is_late': False,
        'is_on_leave': False,
        'is_holiday': False,
        'is_weekend': False,
        'present_count': 0,
        'absent_count': 1,
        'on_leave_count': 0,
        'late_count': 0,
        'field_visit_count': 0,
        'total_hours': 0.0,
        'overtime_minutes': 0,
        'first_arrival': None,
        'last_departure': None,
        'is_open_session': False,
        'is_missing_checkout': False,
        'has_leave_conflict': False,
        'history_unavailable': False,
        'needs_review': False,
        'eligibility_state': ev['eligibility_state'],
        'schedule_state': ev['schedule_state'],
        'attendance_state': ev['attendance_state'],
        'coverage_state': ev['coverage_state'],
        'reason_code': ev['reason_code'],
        'check_in': None,
        'check_in_time': None,
        'check_out_time': None,
        'check_in_time_str': '—',
        'check_out_time_str': '—',
        'check_in_sessions': [],
        'field_visits': [],
    }

def get_daily_report_data(
    report_date=None,
    start_date=None,
    end_date=None,
    employee_id=None,
    branch_id=None,
    allowed_employee_ids=None,
    employee_queryset=None,
    status=None,
    attendance_type=None,
):
    """
    Authoritative daily attendance calculation service.
    Shared by Daily report page and Daily CSV/PDF exports.
    """
    today = timezone.localdate()
    if start_date is None and end_date is None:
        if report_date is None:
            start_date = end_date = today
        else:
            start_date = end_date = report_date
    elif start_date is None:
        start_date = end_date
    elif end_date is None:
        end_date = start_date

    # Query employees
    from django.db.models import Q
    if employee_queryset is not None:
        employees_qs = employee_queryset
    elif employee_id:
        employees_qs = EmployeeProfile.objects.filter(id=employee_id)
    else:
        employees_qs = EmployeeProfile.objects.filter(
            Q(is_active=True) | Q(pk__in=_present_between(start_date, end_date))
        )

    employees_qs = employees_qs.select_related(
        'branch',
        'branch__schedule',
        'master_employee',
        'master_employee__department',
        'master_employee__branch',
        'master_employee__branch__schedule',
    ).order_by('full_name', 'id')

    if employee_queryset is not None:
        pass
    elif allowed_employee_ids is not None:
        employees_qs = employees_qs.filter(id__in=allowed_employee_ids)

    if employee_id:
        employees_qs = employees_qs.filter(id=employee_id)
    if branch_id:
        employees_qs = filter_employees_by_canonical_branch(employees_qs, branch_id)

    employees = list(employees_qs)
    target_emp_ids = [e.id for e in employees]

    # Bulk fetch policies, holidays, approved leaves, attendances
    policies = list(AttendancePolicy.objects.all())
    policies_by_branch = {p.branch_id: p for p in policies if p.branch_id is not None}
    global_policy = next((p for p in policies if p.branch_id is None), None)

    holidays = list(Holiday.objects.filter(date__gte=start_date, date__lte=end_date))
    branch_holidays = defaultdict(set)
    global_holidays = set()
    for h in holidays:
        if h.branch_id:
            branch_holidays[h.branch_id].add(h.date)
        else:
            global_holidays.add(h.date)

    leave_requests = LeaveRequest.objects.filter(
        employee_id__in=target_emp_ids,
        status='approved',
        start_date__lte=end_date,
        end_date__gte=start_date
    ).select_related('leave_type')

    from decimal import Decimal
    approved_leaves = defaultdict(set)
    approved_leave_days = defaultdict(dict)
    for req in leave_requests:
        s_date = max(req.start_date, start_date)
        e_date = min(req.end_date, end_date)
        day_weight = compute_leave_day_weight(req)
        curr = s_date
        while curr <= e_date:
            approved_leaves[req.employee_id].add(curr)
            approved_leave_days[req.employee_id][curr] = (
                approved_leave_days[req.employee_id].get(curr, Decimal('0')) + day_weight
            )
            curr += timedelta(days=1)

    attendances = list(
        Attendance.objects.filter(
            Q(shift_date__gte=start_date, shift_date__lte=end_date)
            | Q(shift_date__isnull=True, date__gte=start_date, date__lte=end_date),
            employee_id__in=target_emp_ids,
        )
        .select_related('employee', 'employee__branch')
        .prefetch_related('locations')
        .order_by('date', 'check_in_time')
    )

    att_map = defaultdict(list)
    for a in attendances:
        effective_date = a.shift_date or a.date
        att_map[(a.employee_id, effective_date)].append(a)

    date_list = []
    curr = start_date
    while curr <= end_date:
        date_list.append(curr)
        curr += timedelta(days=1)

    eligibility_map = build_employment_eligibility_map(employees)
    checkout_provenance_map = build_checkout_provenance_map(attendances)
    missing_history_ctx = _build_missing_history_context(target_emp_ids, start_date, end_date, attendances=attendances)
    coverage_map = _build_coverage_map(target_emp_ids, start_date, end_date)

    schedule_by_emp_id = {
        emp.id: OptimizedSchedule(emp, policies_by_branch, global_policy)
        for emp in employees
    }

    rows = []
    for d in date_list:
        for emp in employees:
            schedule = schedule_by_emp_id[emp.id]
            is_holiday = resolve_employee_holiday(
                emp, d, schedule=schedule, branch_holidays=branch_holidays, global_holidays=global_holidays
            )
            is_on_leave = d in approved_leaves.get(emp.id, set())
            day_leave_days = approved_leave_days.get(emp.id, {}).get(d, Decimal('0')) if is_on_leave else Decimal('0')

            emp_day_atts = att_map.get((emp.id, d), [])
            is_history_missing = (emp.id, d) in missing_history_ctx['activity_dates']
            day_calc = calculate_employee_day(
                emp, d, emp_day_atts,
                schedule=schedule,
                is_holiday=is_holiday,
                is_on_leave=is_on_leave,
                today=today,
                eligibility=eligibility_map.get(emp.id),
                checkout_provenance_map=checkout_provenance_map,
                history_unavailable=is_history_missing,
                coverage=coverage_map.get((emp.id, d)),
                leave_days=day_leave_days,
            )

            ci = day_calc['check_in']
            cis = day_calc['check_in_sessions']
            fvs = day_calc['field_visits']

            # Location without N+1 query:
            loc = next((l for l in ci.locations.all() if l.event == 'check_in'), None) if ci else None

            # Notes
            all_notes = [s.note.strip() for s in (cis or []) + (fvs or []) if getattr(s, 'note', None) and s.note.strip()]
            if all_notes:
                seen_n = set()
                notes = " | ".join(n for n in all_notes if not (n in seen_n or seen_n.add(n)))
            else:
                notes = ci.note if ci and ci.note else (fvs[0].note if fvs and fvs[0].note else '')

            row_data = {
                'employee': emp,
                'date': d,
                'check_in': ci,
                'check_in_sessions': cis,
                'first_arrival': day_calc.get('first_arrival'),
                'last_departure': day_calc.get('last_departure'),
                'is_open_session': day_calc.get('is_open_session', False),
                'is_missing_checkout': day_calc.get('is_missing_checkout', False),
                'has_leave_conflict': day_calc.get('has_leave_conflict', False),
                'check_in_time': day_calc.get('check_in_time'),
                'check_out_time': day_calc.get('check_out_time'),
                'check_in_time_str': day_calc.get('check_in_time_str', '—'),
                'check_out_time_str': day_calc.get('check_out_time_str', ''),
                'total_hours': day_calc['total_hours'],
                'is_incomplete_total': day_calc.get('is_incomplete_total', False),
                'field_visits': fvs,
                'field_visit_times': day_calc.get('field_visit_times', []),
                'field_visit_time_str': day_calc.get('field_visit_time_str', '—'),
                'checkout_provenance': day_calc.get('checkout_provenance', 'none'),
                'checkout_provenance_display': day_calc.get('checkout_provenance_display', '—'),
                'checkout_approval_ref': day_calc.get('checkout_approval_ref', ''),
                'has_corrected_checkout': day_calc.get('has_corrected_checkout', False),
                'location': loc,
                'status': day_calc['status'],
                'status_display': day_calc['status_display'],
                'is_present': day_calc['is_present'],
                'is_absent': day_calc['is_absent'],
                'is_late': day_calc['is_late'],
                'eligibility_unresolved': day_calc.get('eligibility_unresolved', False),
                'history_unavailable': day_calc.get('history_unavailable', False),
                'needs_review': day_calc.get('needs_review', False),
                'needs_time_review': day_calc.get('needs_time_review', False),
                'checkout_needs_review': day_calc.get('checkout_needs_review', False),
                'has_auto_closed_checkout': day_calc.get('has_auto_closed_checkout', False),
                'notes': notes,
                'day_calc': day_calc,
            }

            # Filter by status
            if status:
                sp = status.lower()
                if sp == 'present' and not row_data['is_present']:
                    continue
                elif sp == 'absent' and not row_data['is_absent']:
                    continue
                elif sp == 'late' and row_data['status'] != 'late':
                    continue
                elif sp in ('leave', 'on_leave') and row_data['status'] != 'on_leave':
                    continue
                elif sp in ('on_time', 'scheduled', 'holiday') and row_data['status'] != sp:
                    continue

            # Filter by attendance_type
            if attendance_type:
                at_lower = attendance_type.lower()
                if at_lower in ('check_in', 'office') and len(cis) == 0:
                    continue
                elif at_lower in ('field_visit', 'field') and len(fvs) == 0:
                    continue

            rows.append(row_data)

    present = sum(1 for r in rows if r['is_present'])
    late = sum(1 for r in rows if r['status'] == 'late')
    absent = sum(1 for r in rows if r['is_absent'])
    review_needed = sum(1 for r in rows if r.get('needs_review'))
    unknown_days = sum(1 for r in rows if r.get('history_unavailable'))
    coverage_complete = (unknown_days == 0 and review_needed == 0)
    field_total = sum(len(r['field_visits']) for r in rows)
    total_hours = round(sum(r['total_hours'] for r in rows), 2)

    return {
        'start_date': start_date,
        'end_date': end_date,
        'report_date': start_date,
        'rows': rows,
        'present': present,
        'absent': absent,
        'review_needed': review_needed,
        'unknown_days': unknown_days,
        'coverage_complete': coverage_complete,
        'late': late,
        'field_total': field_total,
        'total_hours': total_hours,
        'employees': employees,
    }

def get_monthly_report_data(
    year,
    month,
    employee_id=None,
    branch_id=None,
    allowed_employee_ids=None,
    employee_queryset=None,
    status=None,
    attendance_type=None,
    page=None,
    page_size=30,
):
    """
    Canonical monthly attendance statistics service (optimized for speed & database access).
    """
    days_in_month = cal_mod.monthrange(year, month)[1]
    all_days = [date(year, month, d) for d in range(1, days_in_month + 1)]
    month_start = date(year, month, 1)
    month_end = date(year, month, days_in_month)
    today = timezone.localdate()

    if year < today.year or (year == today.year and month < today.month):
        max_date = month_end
    elif year == today.year and month == today.month:
        max_date = today
    else:
        max_date = month_start - timedelta(days=1)

    # 1. Fetch active employees and employees active during reporting period
    from django.db.models import Q
    if employee_queryset is not None:
        employees_qs = employee_queryset
    elif employee_id:
        employees_qs = EmployeeProfile.objects.filter(id=employee_id)
    else:
        employees_qs = EmployeeProfile.objects.filter(
            Q(is_active=True)
            | Q(master_employee__in=EmploymentHistory.objects.filter(field_changed='status', effective_date__gte=month_start).values('employee_id'))
            | Q(pk__in=_present_between(month_start, month_end))
        )

    employees_qs = employees_qs.select_related(
        'branch',
        'branch__schedule',
        'master_employee',
        'master_employee__department',
        'master_employee__branch',
        'master_employee__branch__schedule',
    ).order_by('full_name', 'id')

    if employee_queryset is not None:
        pass
    elif allowed_employee_ids is not None:
        employees_qs = employees_qs.filter(id__in=allowed_employee_ids)

    if employee_id:
        employees_qs = employees_qs.filter(id=employee_id)
    if branch_id:
        employees_qs = filter_employees_by_canonical_branch(employees_qs, branch_id)
    
    employees = list(employees_qs)
    employee_ids = [emp.id for emp in employees]

    # 2. Fetch all policies and holidays in bulk
    policies = list(AttendancePolicy.objects.all())
    policies_by_branch = {p.branch_id: p for p in policies if p.branch_id is not None}
    global_policy = next((p for p in policies if p.branch_id is None), None)
    from apps.attendance.schedule_utils import _SCHEDULE_REQUEST_CACHE
    req_cache = _SCHEDULE_REQUEST_CACHE.get()
    if req_cache is not None:
        req_cache['all_policies_loaded'] = True
        req_cache['policies'][None] = global_policy
        for b_id, pol in policies_by_branch.items():
            req_cache['policies'][b_id] = pol

    holidays = list(Holiday.objects.filter(date__gte=month_start, date__lte=month_end))
    branch_holidays = defaultdict(set)
    global_holidays = set()
    for h in holidays:
        if h.branch_id:
            branch_holidays[h.branch_id].add(h.date)
        else:
            global_holidays.add(h.date)

    # 3. Fetch all attendances for the month in one query (ordered deterministically; expiry classified per record)
    att_qs = Attendance.objects.filter(
        Q(shift_date__gte=month_start, shift_date__lte=month_end)
        | Q(shift_date__isnull=True, date__gte=month_start, date__lte=month_end),
        employee_id__in=employee_ids,
    )
    attendances = list(att_qs.order_by('date', 'check_in_time'))
    # The people are already here: joined to each row they were built again thousands of times.
    by_id = {emp.id: emp for emp in employees}
    for att in attendances:
        att._state.fields_cache['employee'] = by_id[att.employee_id]

    att_by_emp_date = defaultdict(list)
    for att in attendances:
        effective_date = att.shift_date or att.date
        att_by_emp_date[(att.employee_id, effective_date)].append(att)

    checkout_provenance_map = build_checkout_provenance_map(attendances)
    missing_history_ctx = _build_missing_history_context(employee_ids, month_start, month_end, attendances=attendances)
    coverage_map = _build_coverage_map(employee_ids, month_start, month_end)

    # 4. Fetch approved leave requests
    leave_requests = LeaveRequest.objects.filter(
        status='approved',
        start_date__lte=month_end,
        end_date__gte=month_start,
        employee_id__in=employee_ids
    ).select_related('leave_type')

    from decimal import Decimal
    approved_leaves_map = defaultdict(dict)
    approved_leave_days_map = defaultdict(dict)
    for req in leave_requests:
        s_date = max(req.start_date, month_start)
        e_date = min(req.end_date, month_end)
        day_weight = compute_leave_day_weight(req)
        curr = s_date
        while curr <= e_date:
            approved_leaves_map[req.employee_id][curr] = req
            approved_leave_days_map[req.employee_id][curr] = (
                approved_leave_days_map[req.employee_id].get(curr, Decimal('0')) + day_weight
            )
            curr += timedelta(days=1)

    # 5. Compute full-scope KPIs per employee using authoritative resolve_employee_holiday
    eligibility_map = build_employment_eligibility_map(employees)
    display_att_lookup = defaultdict(dict)
    daily_status_lookup = defaultdict(dict)
    employee_stats = {}
    matching_entries = []
    materialize_all = (page is None)

    for emp in employees:
        schedule = OptimizedSchedule(emp, policies_by_branch, global_policy)
        emp_elig = eligibility_map.get(emp.id)
        emp_holiday_by_date = {
            d: resolve_employee_holiday(
                emp, d, schedule=schedule, branch_holidays=branch_holidays, global_holidays=global_holidays
            )
            for d in all_days
        }
        emp_month_working_days = sum(1 for d in all_days if not emp_holiday_by_date[d])
        emp_working_days_so_far = sum(
            1 for d in all_days
            if d <= max_date
            and is_date_employed(d, emp, eligibility=emp_elig)[0]
            and not emp_holiday_by_date[d]
        )

        present_count = 0
        scheduled_present_count = 0
        late_count = 0
        total_ot_minutes = 0
        absent_count = 0
        review_needed_count = 0
        time_review_count = 0
        unknown_days_count = 0
        holiday_work_count = 0
        on_leave_count = 0
        field_visit_count = 0
        total_hours = 0.0
        emp_daily_statuses = {} if materialize_all else None
        emp_day_calcs = {} if materialize_all else None
        has_any_ci = False

        for d in all_days:
            day_atts = att_by_emp_date.get((emp.id, d), [])
            if any(a.attendance_type == 'check_in' for a in day_atts):
                has_any_ci = True
            is_holiday = emp_holiday_by_date[d]
            is_on_leave = d in approved_leaves_map.get(emp.id, {})
            day_leave_days = approved_leave_days_map.get(emp.id, {}).get(d, Decimal('0')) if is_on_leave else Decimal('0')
            is_history_missing = (emp.id, d) in missing_history_ctx['activity_dates']

            day_calc = calculate_employee_day(
                emp, d, day_atts,
                schedule=schedule,
                is_holiday=is_holiday,
                is_on_leave=is_on_leave,
                today=today,
                eligibility=emp_elig,
                checkout_provenance_map=checkout_provenance_map,
                history_unavailable=is_history_missing,
                coverage=coverage_map.get((emp.id, d)),
                leave_days=day_leave_days,
                texts=materialize_all,
            )

            if materialize_all:
                emp_day_calcs[d] = day_calc
                if day_calc['check_in']:
                    display_att_lookup[emp.id][d] = day_calc['check_in']
                elif day_atts:
                    display_att_lookup[emp.id][d] = day_atts[0]
                emp_daily_statuses[d.day] = day_calc['monthly_status']
                daily_status_lookup[emp.id][d] = day_calc['monthly_status']

            present_count += day_calc['present_count']
            late_count += day_calc['late_count']
            absent_count += day_calc['absent_count']
            review_needed_count += 1 if day_calc.get('needs_review') else 0
            time_review_count += 1 if day_calc.get('needs_time_review') else 0
            unknown_days_count += 1 if day_calc.get('history_unavailable') else 0
            on_leave_count += day_calc['on_leave_count']
            field_visit_count += day_calc['field_visit_count']
            total_hours += day_calc['total_hours']
            total_ot_minutes += day_calc['overtime_minutes']
            if day_calc['is_present'] and is_holiday:
                holiday_work_count += 1
            elif day_calc['is_present']:
                scheduled_present_count += day_calc['present_count']

        if total_ot_minutes > 0:
            ot_hours = total_ot_minutes // 60
            ot_mins = total_ot_minutes % 60
            ot_display = f"{ot_hours}h {ot_mins}m" if ot_mins > 0 else f"{ot_hours}h"
        else:
            ot_display = '—'

        provisional_att_pct = (
            round((scheduled_present_count / emp_working_days_so_far) * 100, 1)
            if emp_working_days_so_far > 0
            else None
        )
        is_emp_coverage_complete = (unknown_days_count == 0 and review_needed_count == 0)
        att_pct = provisional_att_pct if (is_emp_coverage_complete and provisional_att_pct is not None) else None
        if att_pct is not None:
            att_pct_display = f"{att_pct}%"
        elif emp_working_days_so_far == 0:
            att_pct_display = "N/A"
        else:
            att_pct_display = "Unavailable (Incomplete)"

        # Apply optional status / attendance_type filters
        if status:
            s_lower = status.lower()
            if s_lower == 'present' and present_count == 0:
                continue
            elif s_lower == 'absent' and absent_count == 0:
                continue
            elif s_lower == 'late' and late_count == 0:
                continue
            elif s_lower in ('leave', 'on_leave') and on_leave_count == 0:
                continue
            elif s_lower == 'on_time' and (present_count - late_count) <= 0:
                continue
        if attendance_type:
            at_lower = attendance_type.lower()
            if at_lower in ('field_visit', 'field') and field_visit_count == 0:
                continue
            elif at_lower in ('check_in', 'office') and not has_any_ci:
                continue

        employee_stats[emp.id] = {
            'present_count': present_count,
            'late_count': late_count,
            'total_ot_minutes': total_ot_minutes,
            'overtime_display': ot_display,
            'overtime_hours': round(total_ot_minutes / 60.0, 2),
            'absent_count': absent_count,
            'review_needed_count': review_needed_count,
            'unknown_days_count': unknown_days_count,
            'coverage_complete': is_emp_coverage_complete,
            'holiday_work_count': holiday_work_count,
            'is_overtime_enabled': getattr(emp, 'overtime_enabled', False)
        }

        matching_entries.append({
            'employee': emp,
            'present': present_count,
            'absent': absent_count,
            'review_needed': review_needed_count,
            'needs_time_review': time_review_count > 0,
            'time_review_count': time_review_count,
            'unknown_days': unknown_days_count,
            'coverage_complete': is_emp_coverage_complete,
            'eligibility_unresolved': bool(emp_elig and emp_elig.get('unresolved')),
            'on_leave': on_leave_count,
            'late': late_count,
            'field_visits': field_visit_count,
            'total_hours': round(total_hours, 2),
            'total_ot_minutes': total_ot_minutes,
            'overtime_hours': round(total_ot_minutes / 60.0, 2),
            'overtime': ot_display,
            'overtime_display': ot_display,
            'att_pct': att_pct,
            'att_pct_provisional': provisional_att_pct,
            'att_pct_display': att_pct_display,
            'leave_balances': [],
            'working_days': emp_month_working_days,
            'daily_statuses': emp_daily_statuses if materialize_all else {},
            'day_calcs': emp_day_calcs if materialize_all else {},
            'schedule': schedule,
            '_emp_elig': emp_elig,
            '_holiday_by_date': emp_holiday_by_date,
        })

    # Compute Working Days KPI from per-employee resolved holidays
    emp_wd_counts = [r['working_days'] for r in matching_entries]
    if emp_wd_counts:
        unique_wd = set(emp_wd_counts)
        if len(unique_wd) == 1:
            working_days = emp_wd_counts[0]
            working_days_avg = working_days
            working_days_varies = False
            working_days_label = 'Target days'
        else:
            avg_val = round(sum(emp_wd_counts) / len(emp_wd_counts), 1)
            working_days_avg = int(avg_val) if avg_val == int(avg_val) else avg_val
            working_days_varies = True
            working_days = 'Varies'
            working_days_label = f'Avg {working_days_avg} ({min(emp_wd_counts)}-{max(emp_wd_counts)} days)'
    elif branch_id:
        branch_obj = Branch.objects.filter(id=branch_id).select_related('schedule').first()
        branch_proxy = type('_BranchProxy', (), {
            'branch_id': branch_obj.id if branch_obj else int(branch_id),
            'branch': branch_obj,
            'master_employee': None,
        })()
        branch_sched = OptimizedSchedule(branch_proxy, policies_by_branch, global_policy)
        working_days = sum(
            1 for d in all_days
            if not resolve_employee_holiday(
                branch_proxy, d, schedule=branch_sched, branch_holidays=branch_holidays, global_holidays=global_holidays
            )
        )
        working_days_avg = working_days
        working_days_varies = False
        working_days_label = 'Target days'
    else:
        working_days = 0
        working_days_avg = 0
        working_days_varies = False
        working_days_label = 'Target days'

    # Full-scope totals across all matching authorized employees (invariant to pagination)
    total_present = sum(r['present'] for r in matching_entries)
    total_absent = sum(r['absent'] for r in matching_entries)
    total_review_needed = sum(r['review_needed'] for r in matching_entries)
    total_unknown_days = sum(r.get('unknown_days', 0) for r in matching_entries)
    coverage_complete = (total_unknown_days == 0 and total_review_needed == 0)
    total_on_leave = sum(r['on_leave'] for r in matching_entries)
    total_late = sum(r['late'] for r in matching_entries)
    total_field = sum(r['field_visits'] for r in matching_entries)

    total_ot_all = sum(r.get('total_ot_minutes', 0) for r in matching_entries)
    ot_h_all = total_ot_all // 60
    ot_m_all = total_ot_all % 60
    total_ot_str = f"{ot_h_all}h {ot_m_all}m" if ot_m_all > 0 else f"{ot_h_all}h"
    if total_ot_all == 0:
        total_ot_str = "0h"

    complete_pcts = [r['att_pct'] for r in matching_entries if r.get('att_pct') is not None]
    avg_att_pct = (
        round(sum(complete_pcts) / len(complete_pcts), 1)
        if (matching_entries and total_unknown_days == 0 and len(complete_pcts) == len(matching_entries))
        else None
    )
    avg_att_pct_display = f"{avg_att_pct}%" if avg_att_pct is not None else "Unavailable (Incomplete)"

    # 7. Paginate first (if requested), then materialize detail rows & leave balances ONLY for the active page
    page_obj = None
    if page is not None:
        from django.core.paginator import Paginator
        paginator = Paginator(matching_entries, page_size)
        page_obj = paginator.get_page(page)
        rows = list(page_obj.object_list)
    else:
        rows = matching_entries

    page_emp_ids = [r['employee'].id for r in rows]
    balances_by_emp = defaultdict(list)
    if page_emp_ids:
        leave_types = list(LeaveType.objects.all())
        from apps.employees.models import EmployeeLeaveRule
        rules_qs = EmployeeLeaveRule.objects.filter(employee_id__in=page_emp_ids)
        rules_map = {(r.employee_id, r.leave_type_id): r.days_per_year for r in rules_qs}
        balances_qs = LeaveBalance.objects.filter(employee_id__in=page_emp_ids, year=year).select_related('leave_type')
        for bal in balances_qs:
            balances_by_emp[bal.employee_id].append({
                'type': bal.leave_type,
                'remaining': bal.remaining_days,
                'total': bal.total_days
            })
        for e_id in page_emp_ids:
            emp_bals = balances_by_emp[e_id]
            existing_types = {b['type'].id for b in emp_bals}
            for lt in leave_types:
                if lt.id not in existing_types:
                    limit = rules_map.get((e_id, lt.id), lt.default_days_per_year)
                    emp_bals.append({
                        'type': lt,
                        'remaining': limit,
                        'total': limit
                    })

    for row_item in rows:
        emp = row_item['employee']
        row_item['leave_balances'] = balances_by_emp[emp.id]
        if not materialize_all:
            emp_daily_statuses = {}
            emp_day_calcs = {}
            schedule = row_item['schedule']
            emp_elig = row_item['_emp_elig']
            holiday_by_date = row_item['_holiday_by_date']
            for d in all_days:
                day_atts = att_by_emp_date.get((emp.id, d), [])
                is_holiday = holiday_by_date[d]
                is_on_leave = d in approved_leaves_map.get(emp.id, {})
                day_leave_days = approved_leave_days_map.get(emp.id, {}).get(d, Decimal('0')) if is_on_leave else Decimal('0')
                is_history_missing = (emp.id, d) in missing_history_ctx['activity_dates']
                day_calc = calculate_employee_day(
                    emp, d, day_atts,
                    schedule=schedule,
                    is_holiday=is_holiday,
                    is_on_leave=is_on_leave,
                    today=today,
                    eligibility=emp_elig,
                    checkout_provenance_map=checkout_provenance_map,
                    history_unavailable=is_history_missing,
                    coverage=coverage_map.get((emp.id, d)),
                    leave_days=day_leave_days,
                )
                emp_day_calcs[d] = day_calc
                if day_calc['check_in']:
                    display_att_lookup[emp.id][d] = day_calc['check_in']
                elif day_atts:
                    display_att_lookup[emp.id][d] = day_atts[0]
                emp_daily_statuses[d.day] = day_calc['monthly_status']
                daily_status_lookup[emp.id][d] = day_calc['monthly_status']
            row_item['daily_statuses'] = emp_daily_statuses
            row_item['day_calcs'] = emp_day_calcs
        row_item.pop('_emp_elig', None)
        row_item.pop('_holiday_by_date', None)

    if page_obj is not None:
        page_obj.object_list = rows

    return {
        'year': year,
        'month': month,
        'days_in_month': days_in_month,
        'all_days': all_days,
        'employees': [r['employee'] for r in rows],
        'att_lookup': display_att_lookup,
        'daily_statuses': daily_status_lookup,
        'employee_stats': employee_stats,
        'approved_leaves': approved_leaves_map,
        'rows': rows,
        'page_obj': page_obj,
        'total_count': len(matching_entries),
        'materialized_row_count': len(rows),
        'total_present': total_present,
        'total_absent': total_absent,
        'total_review_needed': total_review_needed,
        'total_unknown_days': total_unknown_days,
        'coverage_complete': coverage_complete,
        'total_on_leave': total_on_leave,
        'total_late': total_late,
        'total_field': total_field,
        'total_overtime': total_ot_str,
        'total_overtime_minutes': total_ot_all,
        'avg_att_pct': avg_att_pct,
        'avg_att_pct_display': avg_att_pct_display,
        'working_days': working_days,
        'working_days_avg': working_days_avg,
        'working_days_varies': working_days_varies,
        'working_days_label': working_days_label,
    }
