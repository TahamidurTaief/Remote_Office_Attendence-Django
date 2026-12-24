import logging
import re
from datetime import datetime, timedelta, time
from django.utils import timezone
from django.conf import settings
from django.db.models import Q

logger = logging.getLogger(__name__)

_WEEKDAY_ALIASES = {
    'mon': 'monday',
    'monday': 'monday',
    'tue': 'tuesday',
    'tues': 'tuesday',
    'tuesday': 'tuesday',
    'wed': 'wednesday',
    'wednesday': 'wednesday',
    'thu': 'thursday',
    'thur': 'thursday',
    'thurs': 'thursday',
    'thursday': 'thursday',
    'fri': 'friday',
    'friday': 'friday',
    'sat': 'saturday',
    'saturday': 'saturday',
    'sun': 'sunday',
    'sunday': 'sunday',
}


_WEEK_ORDER = [
    'sunday',
    'monday',
    'tuesday',
    'wednesday',
    'thursday',
    'friday',
    'saturday',
]


def parse_weekly_holiday_policy_with_errors(raw_policy):
    """
    Parse weekday names/abbreviations separated by comma, semicolon, or slash into
    (days, errors) where `days` is deduplicated in canonical week order and
    `errors` preserves unknown tokens. Empty/whitespace input returns ([], []).
    """
    if raw_policy is None:
        return [], []
    text = str(raw_policy).strip()
    if not text:
        return [], []

    seen = set()
    errors = []
    for token in re.split(r'[,;/]+', text):
        cleaned = token.strip()
        if not cleaned:
            continue
        canonical = _WEEKDAY_ALIASES.get(cleaned.lower())
        if canonical:
            seen.add(canonical)
        else:
            errors.append(cleaned)
            logger.warning("Ignoring unknown weekday in weekly_holiday_policy: %r", cleaned)

    days = [d for d in _WEEK_ORDER if d in seen]
    return days, errors


def parse_weekly_holiday_policy(raw_policy):
    """
    Parse weekday names or abbreviations (comma, semicolon, or slash separated)
    into canonical lowercase weekday names in week order.
    Unknown tokens are ignored with a logged warning.
    """
    days, _ = parse_weekly_holiday_policy_with_errors(raw_policy)
    return days

def _local_time(value):
    """Return the wall-clock time() in the active/local timezone.
    Fixes: aware DateTimeFields are stored in UTC; calling .time()
    directly on them returns UTC time, not Asia/Dhaka local time."""
    if hasattr(value, 'time'):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.time()
    return value

def parse_time_from_string(time_str):
    """Parses a time string into a datetime.time object."""
    time_str = time_str.strip().upper()
    
    # Format: HH:MM (24-hour, e.g. 18:00 or 09:00)
    match = re.match(r'^(\d{1,2}):(\d{2})$', time_str)
    if match:
        h, m = map(int, match.groups())
        if 0 <= h < 24 and 0 <= m < 60:
            return time(h, m)
            
    # Format: HH:MM AM/PM or H:MM AM/PM (e.g. 9:30 AM, 6:00 PM)
    match = re.match(r'^(\d{1,2}):(\d{2})\s*(AM|PM)$', time_str)
    if match:
        h, m, am_pm = match.groups()
        h, m = int(h), int(m)
        if am_pm == 'PM' and h < 12:
            h += 12
        elif am_pm == 'AM' and h == 12:
            h = 0
        if 0 <= h < 24 and 0 <= m < 60:
            return time(h, m)
            
    # Format: H AM/PM or HH AM/PM (e.g. 9 AM, 6 PM)
    match = re.match(r'^(\d{1,2})\s*(AM|PM)$', time_str)
    if match:
        h, am_pm = match.groups()
        h = int(h)
        m = 0
        if am_pm == 'PM' and h < 12:
            h += 12
        elif am_pm == 'AM' and h == 12:
            h = 0
        if 0 <= h < 24:
            return time(h, m)
            
    return None

def parse_shift_times(shift_str):
    """
    Extracts start_time and end_time from shift string.
    Example: "Day Shift (9 AM - 6 PM)" -> (time(9, 0), time(18, 0))
    Example: "Night Shift (20:00 - 05:00)" -> (time(20, 0), time(5, 0))
    """
    if not shift_str:
        return None, None
        
    parts = re.split(r'\s*(?:-|to)\s*', shift_str)
    time_candidates = []
    for part in parts:
        matches = re.findall(r'\b\d{1,2}(?::\d{2})?\s*(?:AM|PM)?\b', part, re.IGNORECASE)
        for m in matches:
            t = parse_time_from_string(m)
            if t is not None:
                time_candidates.append(t)
                
    if len(time_candidates) >= 2:
        return time_candidates[0], time_candidates[1]
        
    matches = re.findall(r'\b\d{1,2}(?::\d{2})?\s*(?:AM|PM)?\b', shift_str, re.IGNORECASE)
    time_candidates = []
    for m in matches:
        t = parse_time_from_string(m)
        if t is not None:
            time_candidates.append(t)
            
    if len(time_candidates) >= 2:
        return time_candidates[0], time_candidates[1]
        
    return None, None

def _get_canonical_branch(employee):
    """Return the employee's canonical branch (preferring master_employee.branch)."""
    if not employee:
        return None
    canonical = getattr(employee, 'canonical_branch', None)
    if canonical is not None:
        return canonical
    master = getattr(employee, 'master_employee', None)
    if master and getattr(master, 'branch_id', None):
        master_branch = getattr(master, 'branch', None)
        if master_branch is not None:
            return master_branch
    return getattr(employee, 'branch', None)


def _get_canonical_branch_id(employee):
    """Return the employee's canonical branch ID (supporting lightweight _MasterLite objects)."""
    if not employee:
        return None
    master = getattr(employee, 'master_employee', None)
    master_branch_id = getattr(master, 'branch_id', None) if master else None
    if master_branch_id is not None:
        return master_branch_id
    branch = _get_canonical_branch(employee)
    if branch is not None:
        return getattr(branch, 'id', None)
    return getattr(employee, 'branch_id', None)


def filter_employees_by_canonical_branch(qs, branch_id, prefix=''):
    """Filter an EmployeeProfile (prefix='') or related queryset (prefix='employee__') by canonical branch."""
    if not branch_id:
        return qs
    return qs.filter(
        Q(**{f'{prefix}master_employee__branch_id': branch_id})
        | (
            (
                Q(**{f'{prefix}master_employee__isnull': True})
                | Q(**{f'{prefix}master_employee__branch_id__isnull': True})
            )
            & Q(**{f'{prefix}branch_id': branch_id})
        )
    )


from contextlib import contextmanager
from contextvars import ContextVar

_SCHEDULE_REQUEST_CACHE = ContextVar('_schedule_request_cache', default=None)


@contextmanager
def schedule_request_cache():
    """Cache resolved schedules, policies, holidays, actors, and default projects for a request/batch."""
    cache = {'schedules': {}, 'policies': {}, 'holidays': {}, 'actors': {}, 'default_projects': {}}
    token = _SCHEDULE_REQUEST_CACHE.set(cache)
    try:
        yield cache
    finally:
        _SCHEDULE_REQUEST_CACHE.reset(token)


class DynamicSchedule:
    def __init__(self, employee):
        self.employee = employee
        # Defaults
        self.office_start_time = time(9, 0)
        self.office_end_time = time(18, 0)
        self.late_after_minutes = 15
        self.early_checkout_before_minutes = 30
        self.overtime_after_minutes = 0
        self.working_days = ['saturday', 'sunday', 'monday', 'tuesday', 'wednesday', 'thursday']
        self.has_branch_working_days = False
        
        canonical_branch = _get_canonical_branch(employee)
        branch_schedule = None
        if canonical_branch:
            try:
                branch_schedule = canonical_branch.schedule
            except:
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

        # Override late grace minutes with policy settings (single query, cached per request if active)
        try:
            from apps.attendance.models import AttendancePolicy
            branch = canonical_branch
            branch_id = branch.id if branch else None
            req_cache = _SCHEDULE_REQUEST_CACHE.get()
            if req_cache is not None and branch_id in req_cache['policies']:
                policy = req_cache['policies'][branch_id]
            elif req_cache is not None and req_cache.get('all_policies_loaded'):
                policy = req_cache['policies'].get(None)
            else:
                if branch:
                    policies = list(
                        AttendancePolicy.objects.filter(
                            Q(branch=branch) | Q(branch__isnull=True)
                        )
                    )
                    policy = next((p for p in policies if p.branch_id == branch_id), None)
                    if policy is None:
                        policy = next((p for p in policies if p.branch_id is None), None)
                else:
                    policy = AttendancePolicy.objects.filter(branch__isnull=True).first()
                if req_cache is not None:
                    req_cache['policies'][branch_id] = policy
            if policy:
                self.late_after_minutes = policy.late_grace_minutes
        except Exception:
            pass

    def get_late_threshold(self):
        start = datetime.combine(datetime.today(), self.office_start_time)
        return (start + timedelta(minutes=self.late_after_minutes)).time()

    def get_early_checkout_threshold(self):
        end = datetime.combine(datetime.today(), self.office_end_time)
        return (end - timedelta(minutes=self.early_checkout_before_minutes)).time()

def get_branch_schedule(employee):
    """Get office schedule wrapper for employee"""
    if not employee:
        return None
    req_cache = _SCHEDULE_REQUEST_CACHE.get()
    emp_id = getattr(employee, 'pk', None)
    if req_cache is not None and emp_id is not None and emp_id in req_cache['schedules']:
        return req_cache['schedules'][emp_id]
    schedule = DynamicSchedule(employee)
    if req_cache is not None and emp_id is not None:
        req_cache['schedules'][emp_id] = schedule
    return schedule


def get_effective_tracking_interval(employee):
    """Return effective auto-tracking interval in minutes (0 = disabled).

    -1 disables tracking for the employee; positive values override the
    branch schedule; 0 falls back to branch.schedule.tracking_interval_minutes.
    """
    if not employee:
        return 0
    emp_interval = getattr(employee, 'tracking_interval', 0) or 0
    if emp_interval < 0:
        return 0
    if emp_interval > 0:
        return int(emp_interval)
    branch = _get_canonical_branch(employee)
    if branch is not None:
        schedule = getattr(branch, 'schedule', None)
        if schedule is not None:
            branch_interval = getattr(schedule, 'tracking_interval_minutes', 0) or 0
            return max(0, int(branch_interval))
    return 0

DAY_NAMES = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')


def resolve_employee_holiday(
    employee,
    target_date,
    schedule=None,
    branch_holidays=None,
    global_holidays=None,
):
    """
    Authoritative holiday resolver shared across attendance, reports, analytics, leave, and payroll.
    Weekly schedule precedence:
      1. Explicit employee weekly_holiday_policy (when non-empty and not just the untouched
         model default 'Friday, Saturday' when a branch OfficeSchedule is configured)
      2. Configured branch OfficeSchedule.working_days (if configured)
      3. Employee default / Company fallback (settings.WORKING_DAYS)
    Public/branch date holidays apply separately on top of the resolved weekly schedule.
    """
    day_name = DAY_NAMES[target_date.weekday()]

    # 1. Explicit employee weekly holiday policy
    master_employee = getattr(employee, 'master_employee', None)
    raw_policy = getattr(master_employee, 'weekly_holiday_policy', None) if master_employee else None
    employee_holidays = parse_weekly_holiday_policy(raw_policy)

    # 2. Configured branch schedule working_days
    has_branch_cfg = getattr(schedule, 'has_branch_working_days', None)
    if has_branch_cfg is None:
        has_branch_cfg = bool(schedule and getattr(schedule, 'working_days', None))

    if employee_holidays:
        is_weekly_holiday = day_name in employee_holidays
    elif has_branch_cfg and getattr(schedule, 'working_days', None):
        branch_working = {w.lower() for w in schedule.working_days}
        is_weekly_holiday = day_name not in branch_working
    else:
        # 3. Company weekly holiday fallback
        working_days = getattr(settings, 'WORKING_DAYS', [0, 1, 2, 3, 5, 6])
        is_weekly_holiday = target_date.weekday() not in working_days

    if is_weekly_holiday:
        return True

    # 4. Public / Branch date holidays (independent of weekly fallback)
    branch_id = _get_canonical_branch_id(employee)
    req_cache = _SCHEDULE_REQUEST_CACHE.get()

    if global_holidays is not None and (not branch_id or branch_holidays is not None):
        if target_date in global_holidays:
            return True
        if branch_id:
            if isinstance(branch_holidays, dict) and target_date in branch_holidays.get(branch_id, set()):
                return True
            if isinstance(branch_holidays, (set, list, tuple)) and target_date in branch_holidays:
                return True
        return False

    if global_holidays is not None and target_date in global_holidays:
        return True

    if branch_id and branch_holidays is not None:
        if isinstance(branch_holidays, dict) and target_date in branch_holidays.get(branch_id, set()):
            return True
        if isinstance(branch_holidays, (set, list, tuple)) and target_date in branch_holidays:
            return True

    cache_key = (target_date, branch_id)
    if req_cache is not None and cache_key in req_cache['holidays']:
        return req_cache['holidays'][cache_key]

    is_date_holiday = False
    try:
        from apps.branches.models import Holiday
        q = Q()
        if global_holidays is None:
            q |= Q(branch__isnull=True)
        if branch_id and branch_holidays is None:
            q |= Q(branch_id=branch_id)
        if q:
            is_date_holiday = Holiday.objects.filter(date=target_date).filter(q).exists()
    except Exception:
        pass

    if req_cache is not None:
        req_cache['holidays'][cache_key] = is_date_holiday
    return is_date_holiday


def is_employee_holiday(employee, target_date):
    """
    Returns True if target_date is a weekly or public holiday for the employee.
    """
    schedule = get_branch_schedule(employee)
    return resolve_employee_holiday(employee, target_date, schedule=schedule)


def get_employee_weekly_working_days(employee, schedule=None):
    """
    Return the set of canonical lowercase weekday names on which `employee` works,
    delegating all 7 weekdays to `resolve_employee_holiday` (ignoring date-specific holidays).
    """
    from datetime import date as _date
    resolved_schedule = schedule if schedule is not None else get_branch_schedule(employee)
    sat_ref = _date(2026, 1, 3)  # Known Saturday
    working_days = set()
    for offset in range(7):
        ref_date = sat_ref + timedelta(days=offset)
        if not resolve_employee_holiday(
            employee,
            ref_date,
            schedule=resolved_schedule,
            branch_holidays=set(),
            global_holidays=set(),
        ):
            working_days.add(ref_date.strftime('%A').lower())
    return working_days


def count_employee_working_days(
    employee,
    start_date,
    end_date,
    schedule=None,
    branch_holidays=None,
    global_holidays=None,
):
    """
    Count non-holiday working days for `employee` in [start_date, end_date] inclusive,
    delegating every day to `resolve_employee_holiday`.
    """
    if not start_date or not end_date or start_date > end_date:
        return 0
    resolved_schedule = schedule if schedule is not None else get_branch_schedule(employee)
    days_count = 0
    curr = start_date
    while curr <= end_date:
        if not resolve_employee_holiday(
            employee,
            curr,
            schedule=resolved_schedule,
            branch_holidays=branch_holidays,
            global_holidays=global_holidays,
        ):
            days_count += 1
        curr += timedelta(days=1)
    return days_count

def compute_leave_day_weight(leave_req_or_days, start_date=None, end_date=None):
    """
    Return the per-day leave weight (e.g. Decimal('0.5') for half-day, Decimal('1.0') for full-day)
    for late-arrival evaluation. Multi-day leaves always cover full working days (1.0 per day).
    """
    from decimal import Decimal
    if hasattr(leave_req_or_days, 'start_date'):
        s_d = leave_req_or_days.start_date
        e_d = leave_req_or_days.end_date
        num_days = leave_req_or_days.number_of_days
    else:
        s_d = start_date
        e_d = end_date
        num_days = leave_req_or_days
    if num_days is None:
        return Decimal('1.0')
    if s_d is not None and e_d is not None and s_d == e_d:
        return Decimal(str(num_days))
    return Decimal('1.0')


def get_approved_leave_days_for_date(employee, target_date):
    """
    Return total approved LeaveRequest day weight for (employee, target_date) as Decimal.
    Uses _SCHEDULE_REQUEST_CACHE when active to avoid duplicate queries within a request/batch.
    """
    from decimal import Decimal
    if not employee or not getattr(employee, 'pk', None) or target_date is None:
        return Decimal('0')

    req_cache = _SCHEDULE_REQUEST_CACHE.get()
    cache_key = (employee.pk, target_date)
    if req_cache is not None and 'leave_days' in req_cache and cache_key in req_cache['leave_days']:
        return req_cache['leave_days'][cache_key]

    from apps.leave.models import LeaveRequest
    total = Decimal('0')
    for lr in LeaveRequest.objects.filter(
        employee=employee,
        status='approved',
        start_date__lte=target_date,
        end_date__gte=target_date,
    ).only('start_date', 'end_date', 'number_of_days'):
        total += compute_leave_day_weight(lr)

    if req_cache is not None:
        req_cache.setdefault('leave_days', {})[cache_key] = total
    return total


def resolve_shift_date(check_in_time, schedule=None, shift_date=None, tz=None):
    """
    Resolve the shift start calendar date for `check_in_time`.
    For overnight shifts (end_time <= start_time), arrivals strictly before end_time
    belong to the shift that started on the previous calendar day.
    """
    if shift_date is not None:
        return shift_date
    if check_in_time is None:
        return None
    active_tz = tz or timezone.get_current_timezone()
    local_in = _localize_dt(check_in_time, active_tz)
    start_time = getattr(schedule, 'office_start_time', None) if schedule else None
    end_time = getattr(schedule, 'office_end_time', None) if schedule else None
    if start_time is not None and end_time is not None:
        win = resolve_checkout_window(
            check_in_time,
            schedule_times=(start_time, end_time),
            tz=active_tz,
        )
        if win.get('resolved') and win.get('shift_date') is not None:
            return win['shift_date']
    return local_in.date()


def get_shift_late_threshold_dt(shift_date, schedule, leave_days=None, tz=None):
    """
    Compute the late-arrival threshold datetime anchored to `shift_date` (handling
    overnight thresholds that cross midnight, e.g. 23:50 + 15m -> next day 00:05).

    Approved half-day leave rule (number_of_days == 0.5):
      LeaveRequest does not record whether a 0.5-day leave covers the first half
      (morning) or second half (afternoon) of the shift. Therefore, on a day with
      approved half-day leave (0 < leave_days < 1), the half already covered by
      leave is treated as the first half of the shift (shift_duration / 2 from
      shift start), so a check-in is NOT counted late unless it exceeds
      (shift_start + shift_duration / 2 + late_after_minutes).
    """
    from decimal import Decimal

    start_time = getattr(schedule, 'office_start_time', None)
    end_time = getattr(schedule, 'office_end_time', None)
    grace_minutes = getattr(schedule, 'late_after_minutes', None)

    is_half_day_leave = False
    if leave_days is not None:
        leave_dec = Decimal(str(leave_days))
        is_half_day_leave = Decimal('0') < leave_dec < Decimal('1')

    if start_time is not None and grace_minutes is not None:
        shift_start_dt = datetime.combine(shift_date, start_time)
        half_offset = timedelta(0)
        if is_half_day_leave:
            if end_time is not None:
                end_date = shift_date + timedelta(days=1) if end_time <= start_time else shift_date
                shift_duration = datetime.combine(end_date, end_time) - shift_start_dt
                half_offset = shift_duration / 2
            else:
                half_offset = timedelta(hours=4)
        threshold = shift_start_dt + half_offset + timedelta(minutes=int(grace_minutes))
    else:
        late_threshold_time = schedule.get_late_threshold()
        threshold = datetime.combine(shift_date, late_threshold_time)
        if is_half_day_leave:
            threshold += timedelta(hours=4)

    if tz is not None:
        threshold = timezone.make_aware(threshold, tz)
    return threshold


def is_check_in_late(
    check_in_time,
    schedule,
    shift_date=None,
    is_holiday=None,
    is_on_leave=False,
    leave_days=None,
    tz=None,
):
    """
    Single canonical late-arrival check shared across check-in status,
    attendance daily/monthly reports, analytics, and payroll late counts.

    - Overnight shifts compare check-in against the late threshold on `shift_date`
      (not the calendar date of check_in_time).
    - Holidays with a check-in are never counted late.
    - Full-day approved leave (>= 1.0) is never counted late.
    - Approved half-day leave (0.5) is not counted late for the half covered by
      leave (threshold advances by half of the shift duration).
    """
    from decimal import Decimal

    if not check_in_time or not schedule:
        return False

    active_tz = tz or (timezone.get_current_timezone() if timezone.is_aware(check_in_time) else None)
    resolved_shift_date = resolve_shift_date(
        check_in_time,
        schedule=schedule,
        shift_date=shift_date,
        tz=active_tz,
    )

    employee = getattr(schedule, 'employee', None)
    if is_holiday is None:
        is_holiday = bool(employee and is_employee_holiday(employee, resolved_shift_date))
    if is_holiday:
        return False

    effective_leave_days = leave_days
    if effective_leave_days is None:
        if is_on_leave:
            effective_leave_days = Decimal('1.0')
        elif employee is not None and getattr(employee, 'pk', None) is not None:
            effective_leave_days = get_approved_leave_days_for_date(employee, resolved_shift_date)

    if effective_leave_days is not None and Decimal(str(effective_leave_days)) >= Decimal('1'):
        return False

    threshold = get_shift_late_threshold_dt(
        resolved_shift_date,
        schedule,
        leave_days=effective_leave_days,
        tz=active_tz,
    )
    return check_in_time > threshold


def calculate_attendance_status(
    check_in_time,
    schedule,
    shift_date=None,
    is_holiday=None,
    is_on_leave=False,
    leave_days=None,
):
    """
    Returns: 'on_time', 'late', 'holiday_attendance'
    """
    if not schedule:
        return 'on_time'

    resolved_shift_date = resolve_shift_date(check_in_time, schedule=schedule, shift_date=shift_date)
    employee = getattr(schedule, 'employee', None)
    if is_holiday is None:
        is_holiday = bool(employee and is_employee_holiday(employee, resolved_shift_date))
    if is_holiday:
        return 'holiday_attendance'

    if is_check_in_late(
        check_in_time,
        schedule,
        shift_date=resolved_shift_date,
        is_holiday=False,
        is_on_leave=is_on_leave,
        leave_days=leave_days,
    ):
        return 'late'
    return 'on_time'

def calculate_overtime(check_out_time, schedule, employee, session_date=None):
    """
    Returns overtime in minutes or 0
    Only for employees with overtime_enabled=True
    """
    if not schedule:
        return 0
    if not employee.overtime_enabled:
        return 0
    
    if session_date is None:
        if timezone.is_aware(check_out_time):
            session_date = timezone.localtime(check_out_time).date()
        else:
            session_date = check_out_time.date()
            
    end_date = session_date
    if schedule.office_end_time < schedule.office_start_time:
        end_date = session_date + timedelta(days=1)

    end_time = datetime.combine(end_date, schedule.office_end_time)
    if timezone.is_aware(check_out_time):
        end_time = timezone.make_aware(end_time, timezone.get_current_timezone())
        
    overtime_starts = end_time + timedelta(
        minutes=schedule.overtime_after_minutes)
    
    if check_out_time > overtime_starts:
        diff = check_out_time - overtime_starts
        return int(diff.total_seconds() / 60)
    return 0


def calculate_daily_overtime_shares(employee, date, schedule=None, override_session=None):
    """
    Merge all closed non-expired check_in sessions of (employee, date) and count
    only minutes after (shift end + overtime_after_minutes), once.
    Returns (total_minutes, {id(session): share_minutes}, ordered_sessions).
    """
    from apps.attendance.models import Attendance

    if not employee or not date or not getattr(employee, 'overtime_enabled', False):
        return 0, {}, []

    resolved_schedule = schedule or get_branch_schedule(employee)
    if not resolved_schedule:
        return 0, {}, []

    qs = Attendance.objects.filter(
        employee=employee,
        date=date,
        attendance_type='check_in',
        is_expired=False,
        check_in_time__isnull=False,
        check_out_time__isnull=False,
    )
    if override_session is not None and getattr(override_session, 'pk', None):
        qs = qs.exclude(pk=override_session.pk)

    sessions = [s for s in qs if s.check_out_time > s.check_in_time]
    if (
        override_session is not None
        and getattr(override_session, 'attendance_type', 'check_in') == 'check_in'
        and not getattr(override_session, 'is_expired', False)
        and override_session.date == date
        and override_session.check_in_time
        and override_session.check_out_time
        and override_session.check_out_time > override_session.check_in_time
    ):
        sessions.append(override_session)

    if not sessions:
        return 0, {}, []

    sessions.sort(key=lambda s: (s.check_in_time, s.check_out_time, s.pk or 0))

    end_date = date
    if resolved_schedule.office_end_time < resolved_schedule.office_start_time:
        end_date = date + timedelta(days=1)

    end_dt = datetime.combine(end_date, resolved_schedule.office_end_time)
    if timezone.is_aware(sessions[0].check_in_time):
        end_dt = timezone.make_aware(end_dt, timezone.get_current_timezone())

    overtime_starts = end_dt + timedelta(
        minutes=int(getattr(resolved_schedule, 'overtime_after_minutes', 0) or 0)
    )

    cursor = overtime_starts
    cum_ot_seconds = 0.0
    prev_cum_minutes = 0
    shares = {}
    for s in sessions:
        eff_start = max(s.check_in_time, cursor)
        if s.check_out_time > eff_start:
            cum_ot_seconds += (s.check_out_time - eff_start).total_seconds()
            cursor = s.check_out_time
        cum_minutes = int(cum_ot_seconds // 60)
        shares[id(s)] = cum_minutes - prev_cum_minutes
        prev_cum_minutes = cum_minutes

    return prev_cum_minutes, shares, sessions


def calculate_daily_overtime(employee, date, schedule=None):
    """
    Merge all closed check_in sessions of (employee, date) into non-overlapping intervals
    and return total minutes worked after (shift end + overtime_after_minutes).
    """
    total_minutes, _, _ = calculate_daily_overtime_shares(employee, date, schedule=schedule)
    return total_minutes


def apply_daily_overtime_shares(employee, date, schedule=None, target_session=None, save_siblings=True):
    """
    Allocate the merged daily overtime across closed sessions on (employee, date)
    so per-session overtime_minutes sum to calculate_daily_overtime(employee, date).
    """
    from apps.attendance.models import OvertimeRequest

    _, shares, sessions = calculate_daily_overtime_shares(
        employee, date, schedule=schedule, override_session=target_session
    )
    req_status = (
        OvertimeRequest.objects.filter(employee=employee, date=date)
        .values_list('status', flat=True)
        .first()
    )

    def _assign(session_obj, share_mins):
        if share_mins > 0:
            session_obj.overtime_minutes = share_mins
            if req_status in ('approved', 'rejected'):
                session_obj.ot_status = req_status
            elif session_obj.ot_status not in ('approved', 'rejected'):
                session_obj.ot_status = 'pending'
        else:
            session_obj.overtime_minutes = 0
            session_obj.ot_status = 'none'

    if target_session is not None:
        _assign(target_session, shares.get(id(target_session), 0))

    if save_siblings:
        for s in sessions:
            if s is target_session or not s.pk:
                continue
            prev_mins = s.overtime_minutes
            prev_status = s.ot_status
            _assign(s, shares.get(id(s), 0))
            if s.overtime_minutes != prev_mins or s.ot_status != prev_status:
                s.save(update_fields=['overtime_minutes', 'ot_status'])

def calculate_early_checkout(check_out_time, schedule, session_date=None):
    """Returns True if employee left early"""
    if not schedule:
        return False
    
    if session_date is None:
        if timezone.is_aware(check_out_time):
            session_date = timezone.localtime(check_out_time).date()
        else:
            session_date = check_out_time.date()
            
    employee = getattr(schedule, 'employee', None)
    if employee and is_employee_holiday(employee, session_date):
        return False
        
    threshold_time = schedule.get_early_checkout_threshold()
    end_date = session_date
    if schedule.office_end_time < schedule.office_start_time:
        end_date = session_date + timedelta(days=1)

    threshold = datetime.combine(end_date, threshold_time)
    if timezone.is_aware(check_out_time):
        threshold = timezone.make_aware(threshold, timezone.get_current_timezone())
        
    return check_out_time < threshold


def resolve_shift_schedule_times(employee, snapshot=None):
    """
    Resolve (start_time, end_time, source, error) without guessing defaults.
    Precedence:
      1. Immutable session snapshot (if provided)
      2. Explicit master_employee.shift string
      3. Branch OfficeSchedule
    Returns (None, None, 'unresolved', reason) when no valid schedule exists.
    """
    if snapshot is not None:
        s_time = snapshot.get('shift_start_time') if isinstance(snapshot, dict) else getattr(snapshot, 'shift_start_time', None)
        e_time = snapshot.get('shift_end_time') if isinstance(snapshot, dict) else getattr(snapshot, 'shift_end_time', None)
        if s_time is not None and e_time is not None:
            return s_time, e_time, 'snapshot', None
        return None, None, 'unresolved', 'Incomplete schedule snapshot.'

    if not employee:
        return None, None, 'unresolved', 'Employee is required to resolve schedule.'

    master_employee = getattr(employee, 'master_employee', None)
    raw_shift = getattr(master_employee, 'shift', None) if master_employee else None
    if raw_shift and str(raw_shift).strip():
        s_time, e_time = parse_shift_times(str(raw_shift))
        if s_time is not None and e_time is not None:
            return s_time, e_time, 'employee_shift', None
        if str(raw_shift).strip().lower() != 'day shift':
            return None, None, 'unresolved', f'Unparseable employee shift: {raw_shift}'

    branch = _get_canonical_branch(employee)
    branch_schedule = None
    if branch:
        try:
            branch_schedule = branch.schedule
        except Exception:
            branch_schedule = None

    if branch_schedule:
        s_time = branch_schedule.office_start_time
        e_time = branch_schedule.office_end_time
        if isinstance(s_time, str):
            s_time = parse_time_from_string(s_time)
        if isinstance(e_time, str):
            e_time = parse_time_from_string(e_time)
        if s_time is not None and e_time is not None:
            return s_time, e_time, 'branch_schedule', None

    return None, None, 'unresolved', 'No branch schedule or employee shift configured.'


def _localize_dt(dt, tz):
    if timezone.is_aware(dt):
        return timezone.localtime(dt, tz)
    return timezone.make_aware(dt, tz)


def resolve_checkout_window(check_in_time, employee=None, schedule_times=None, snapshot=None, tz=None):
    """
    Pure resolver for a concrete shift instance and its next daily shift-start boundary.
    Holidays never extend the deadline.
    """
    active_tz = tz or timezone.get_current_timezone()

    if schedule_times is not None:
        start_time, end_time = schedule_times
        source = 'explicit'
        err = None if (start_time is not None and end_time is not None) else 'Incomplete schedule times.'
    else:
        start_time, end_time, source, err = resolve_shift_schedule_times(employee, snapshot=snapshot)

    if err or start_time is None or end_time is None:
        return {
            'resolved': False,
            'source': source,
            'reason': err or 'unresolved_schedule',
            'shift_date': None,
            'shift_start_at': None,
            'shift_end_at': None,
            'checkout_deadline_at': None,
            'is_overnight': None,
        }

    local_in = _localize_dt(check_in_time, active_tz)
    is_overnight = end_time <= start_time

    # Early arrival / overnight shift-date assignment:
    # For overnight shifts (e.g. 22:00-06:00), arrivals strictly before end_time (00:00-05:59)
    # belong to the shift that started on the previous calendar day; arrivals >= end_time
    # (including early arrivals before 22:00) belong to the shift starting on local_in.date().
    if is_overnight and local_in.time() < end_time:
        shift_date = local_in.date() - timedelta(days=1)
    else:
        shift_date = local_in.date()

    shift_start_at = timezone.make_aware(datetime.combine(shift_date, start_time), active_tz)
    end_date = shift_date + timedelta(days=1) if is_overnight else shift_date
    shift_end_at = timezone.make_aware(datetime.combine(end_date, end_time), active_tz)
    next_shift_start_at = timezone.make_aware(
        datetime.combine(shift_date + timedelta(days=1), start_time),
        active_tz,
    )
    if is_overnight or local_in > shift_end_at:
        checkout_deadline_at = next_shift_start_at
    else:
        max_hours = int(getattr(settings, 'ATTENDANCE_MAX_CHECKOUT_AFTER_SHIFT_HOURS', 6))
        checkout_deadline_at = min(
            shift_end_at + timedelta(hours=max_hours),
            next_shift_start_at,
        )

    return {
        'resolved': True,
        'source': source,
        'reason': None,
        'shift_date': shift_date,
        'shift_start_at': shift_start_at,
        'shift_end_at': shift_end_at,
        'checkout_deadline_at': checkout_deadline_at,
        'is_overnight': is_overnight,
    }


def evaluate_checkout_eligibility(check_in_time, checkout_time, employee=None, schedule_times=None, snapshot=None, tz=None):
    """
    Pure evaluator: permits checkout strictly before checkout_deadline_at;
    at or after checkout_deadline_at requires the missing-checkout correction workflow.
    """
    window = resolve_checkout_window(
        check_in_time=check_in_time,
        employee=employee,
        schedule_times=schedule_times,
        snapshot=snapshot,
        tz=tz,
    )
    if not window['resolved']:
        return {
            **window,
            'allowed': False,
            'requires_correction_workflow': False,
        }

    active_tz = tz or timezone.get_current_timezone()
    local_out = _localize_dt(checkout_time, active_tz)
    deadline = window['checkout_deadline_at']
    allowed = local_out < deadline
    return {
        **window,
        'allowed': allowed,
        'requires_correction_workflow': not allowed,
        'reason': None if allowed else 'checkout_window_expired',
    }


def is_session_open_for_event(session, event_time, employee=None, local_today=None):
    """
    Determine whether an open check-in session is still within its active checkout
    window at `event_time` using resolve_checkout_window's deadline, or falling back
    to same local date and before 23:59:59 when schedule is unresolved.
    """
    has_snapshot = (
        session.shift_start_time is not None
        and session.shift_end_time is not None
        and session.check_in_time is not None
    )
    if has_snapshot:
        win = resolve_checkout_window(session.check_in_time, snapshot=session)
    elif session.checkout_deadline_at is not None:
        return event_time < session.checkout_deadline_at
    elif session.check_in_time is not None:
        win = resolve_checkout_window(
            session.check_in_time,
            employee=employee or session.employee,
        )
    else:
        win = {'resolved': False}

    if win.get('resolved'):
        deadline = (
            min(session.checkout_deadline_at, win['checkout_deadline_at'])
            if session.checkout_deadline_at is not None
            else win['checkout_deadline_at']
        )
        return event_time < deadline

    if session.checkout_deadline_at is not None:
        return event_time < session.checkout_deadline_at

    active_tz = timezone.get_current_timezone()
    local_ev = _localize_dt(event_time, active_tz)
    ref_today = local_today if local_today is not None else local_ev.date()
    return session.date == ref_today and local_ev.time() < time(23, 59, 59)


PENDING_FORGOT_CHECKOUT_STATUSES = ('pending_manager', 'pending_hr')


def get_pending_forgot_checkout_session_ids(sessions):
    """Return Attendance IDs among `sessions` that have a ForgotCheckoutRequest pending approval."""
    from apps.attendance.models import ForgotCheckoutRequest

    session_ids = [s.id for s in sessions if getattr(s, 'id', None) is not None]
    if not session_ids:
        return set()
    return set(
        ForgotCheckoutRequest.objects.filter(
            attendance_id__in=session_ids,
            status__in=PENDING_FORGOT_CHECKOUT_STATUSES,
        ).values_list('attendance_id', flat=True)
    )


def get_current_active_session_info(employee, now=None, policy=None):
    """
    Resolve the employee's currently eligible active check-in session using a single
    bounded query, without mutating or auto-closing historical unresolved sessions.
    """
    from apps.attendance.models import Attendance, ForgotCheckoutRequest

    if not employee:
        return {
            'active_session': None,
            'unresolved_past_count': 0,
            'unresolved_session': None,
            'pending_forgot_checkout_session': None,
            'rejected_forgot_checkout_reason': None,
        }

    ref_now = now or timezone.localtime()
    local_today = timezone.localdate(ref_now)

    open_sessions = list(
        Attendance.objects.filter(
            employee=employee,
            attendance_type='check_in',
            check_out_time__isnull=True,
            is_expired=False,
        ).order_by('-check_in_time')[:10]
    )

    if not open_sessions:
        return {
            'active_session': None,
            'unresolved_past_count': 0,
            'unresolved_session': None,
            'pending_forgot_checkout_session': None,
            'rejected_forgot_checkout_reason': None,
        }

    active = None
    past_sessions = []
    for s in open_sessions:
        eligible = is_session_open_for_event(s, ref_now, employee=employee, local_today=local_today)
        if eligible and active is None:
            active = s
        elif not eligible:
            past_sessions.append(s)

    pending_ids = set()
    latest_req_by_att = {}
    past_ids = [s.id for s in past_sessions if getattr(s, 'id', None) is not None]
    if past_ids:
        for req in ForgotCheckoutRequest.objects.filter(
            attendance_id__in=past_ids
        ).order_by('-requested_at', '-id'):
            if req.attendance_id not in latest_req_by_att:
                latest_req_by_att[req.attendance_id] = req
            if req.status in PENDING_FORGOT_CHECKOUT_STATUSES:
                pending_ids.add(req.attendance_id)

    past_count = 0
    unresolved_session = None
    pending_forgot_checkout_session = None
    for s in past_sessions:
        if s.id in pending_ids:
            if pending_forgot_checkout_session is None:
                pending_forgot_checkout_session = s
        else:
            past_count += 1
            if unresolved_session is None:
                unresolved_session = s

    rejected_reason = None
    if unresolved_session is not None:
        latest_req = latest_req_by_att.get(unresolved_session.id)
        if latest_req is not None and latest_req.status == 'rejected':
            rejected_reason = (latest_req.rejection_reason or '').strip() or 'No reason provided'

    return {
        'active_session': active,
        'unresolved_past_count': past_count,
        'unresolved_session': unresolved_session,
        'pending_forgot_checkout_session': pending_forgot_checkout_session,
        'rejected_forgot_checkout_reason': rejected_reason,
    }
