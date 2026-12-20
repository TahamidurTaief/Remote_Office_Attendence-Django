import decimal
from django.db.models import Q

from apps.attendance.models import Attendance


def find_overlapping_session(employee, check_in_time, check_out_time=None, exclude_pk=None):
    """
    Return an existing non-expired check_in Attendance session for `employee`
    that overlaps [check_in_time, check_out_time], or None when disjoint.
    Back-to-back sessions sharing only an endpoint (end_a == start_b) do not overlap.
    """
    if not employee or not check_in_time:
        return None

    qs = Attendance.objects.filter(
        employee=employee,
        attendance_type='check_in',
        is_expired=False,
        check_in_time__isnull=False,
    )
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)

    if check_out_time is None:
        return qs.filter(
            Q(check_out_time__isnull=True)
            | Q(check_in_time__lte=check_in_time, check_out_time__gt=check_in_time)
        ).first()

    return qs.filter(
        Q(check_out_time__isnull=False, check_in_time__lt=check_out_time, check_out_time__gt=check_in_time)
        | Q(check_out_time__isnull=True, check_in_time__gte=check_in_time, check_in_time__lt=check_out_time)
    ).first()


def recalculate_session(attendance):
    """
    Recalculate derived fields on an Attendance check_in session in-place:
    - total_hours (Decimal, or None when check_out_time is cleared)
    - is_early_checkout
    - overtime_minutes and ot_status
    - status (holiday_attendance on holidays; late/on_time on first session of day, on_time on subsequent)
    """
    from apps.attendance.schedule_utils import (
        apply_daily_overtime_shares,
        calculate_attendance_status,
        calculate_early_checkout,
        get_branch_schedule,
        is_employee_holiday,
    )

    schedule = get_branch_schedule(attendance.employee)

    if attendance.check_in_time and attendance.check_out_time:
        diff_seconds = (attendance.check_out_time - attendance.check_in_time).total_seconds()
        diff_hours = max(0.0, diff_seconds / 3600.0)
        attendance.total_hours = decimal.Decimal(str(round(diff_hours, 2))).quantize(decimal.Decimal('0.01'))

        attendance.is_early_checkout = calculate_early_checkout(
            attendance.check_out_time, schedule, attendance.date
        )
        apply_daily_overtime_shares(
            attendance.employee,
            attendance.date,
            schedule=schedule,
            target_session=attendance,
            save_siblings=True,
        )
    else:
        attendance.total_hours = None
        attendance.is_early_checkout = False
        attendance.overtime_minutes = 0
        attendance.ot_status = 'none'
        if attendance.employee_id and attendance.date:
            apply_daily_overtime_shares(
                attendance.employee,
                attendance.date,
                schedule=schedule,
                target_session=attendance,
                save_siblings=True,
            )

    if getattr(attendance, 'attendance_type', 'check_in') == 'check_in' and attendance.check_in_time:
        session_date = attendance.shift_date or attendance.date
        if is_employee_holiday(attendance.employee, session_date):
            attendance.status = 'holiday_attendance'
        else:
            other_qs = Attendance.objects.filter(
                Q(shift_date=session_date) | Q(shift_date__isnull=True, date=session_date),
                employee=attendance.employee,
                attendance_type='check_in',
                is_expired=False,
                check_in_time__isnull=False,
            )
            if attendance.pk:
                other_qs = other_qs.exclude(pk=attendance.pk)
            earlier_exists = other_qs.filter(check_in_time__lt=attendance.check_in_time).exists()
            if not earlier_exists:
                attendance.status = calculate_attendance_status(
                    attendance.check_in_time,
                    schedule,
                    shift_date=session_date,
                    is_holiday=False,
                )
            else:
                attendance.status = 'on_time'

    return attendance
