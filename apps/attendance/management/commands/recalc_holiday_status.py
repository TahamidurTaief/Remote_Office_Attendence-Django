import datetime

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.attendance.models import Attendance
from apps.attendance.schedule_utils import (
    calculate_attendance_status,
    get_branch_schedule,
    is_employee_holiday,
)


class Command(BaseCommand):
    help = 'Recalculate Attendance.status for check_in records from a start date using canonical holiday/late logic'

    def add_arguments(self, parser):
        parser.add_argument(
            '--from',
            dest='from_date',
            type=str,
            required=True,
            help='Start date inclusive (YYYY-MM-DD)',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview status updates without writing to the database',
        )

    def handle(self, *args, **options):
        from_str = options.get('from_date')
        dry_run = options.get('dry_run', False)

        try:
            from_date = datetime.datetime.strptime(from_str, '%Y-%m-%d').date()
        except (TypeError, ValueError):
            raise CommandError('Invalid --from date format. Use YYYY-MM-DD.')

        records = list(
            Attendance.objects.filter(
                attendance_type='check_in',
                date__gte=from_date,
                is_expired=False,
                check_in_time__isnull=False,
            )
            .exclude(status='absent')
            .select_related(
                'employee',
                'employee__branch',
                'employee__branch__schedule',
                'employee__master_employee',
                'employee__master_employee__branch',
                'employee__master_employee__branch__schedule',
            )
            .order_by('employee_id', 'date', 'check_in_time', 'id')
        )

        to_update = []
        seen_day_keys = set()
        holiday_cache = {}
        schedule_cache = {}

        for rec in records:
            emp = rec.employee
            session_date = rec.shift_date or rec.date
            day_key = (emp.id, session_date)
            is_first_today = day_key not in seen_day_keys
            seen_day_keys.add(day_key)

            if day_key not in holiday_cache:
                holiday_cache[day_key] = is_employee_holiday(emp, session_date)
            is_holiday = holiday_cache[day_key]

            if is_holiday:
                new_status = 'holiday_attendance'
            elif is_first_today:
                if emp.id not in schedule_cache:
                    schedule_cache[emp.id] = get_branch_schedule(emp)
                new_status = calculate_attendance_status(
                    rec.check_in_time,
                    schedule_cache[emp.id],
                    shift_date=session_date,
                    is_holiday=False,
                )
            else:
                new_status = 'on_time'

            if rec.status != new_status:
                self.stdout.write(
                    f"Attendance#{rec.id} emp={emp.employee_id} date={rec.date}: {rec.status} -> {new_status}"
                )
                rec.status = new_status
                to_update.append(rec)

        if not dry_run and to_update:
            with transaction.atomic():
                Attendance.objects.bulk_update(to_update, ['status'], batch_size=500)

        mode = 'DRY RUN' if dry_run else 'APPLIED'
        self.stdout.write(
            f"[{mode}] Checked {len(records)} check_in record(s) from {from_date}; "
            f"{len(to_update)} status change(s)."
        )
