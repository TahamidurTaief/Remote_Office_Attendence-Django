"""Working minutes, so an enquiry on Thursday night is not overdue on Friday."""
from datetime import datetime, time, timedelta

from django.utils import timezone

from apps.tenants.app_settings import get_setting


def _parse(text):
    hours, minutes = text.split(':')
    return time(int(hours), int(minutes))


def add_working_minutes(start, minutes, tenant=None):
    """Moment at which ``minutes`` of working time have passed since ``start``."""
    from apps.branches.models import Holiday
    opens, closes = _parse(get_setting('crm.work_start', tenant)), _parse(get_setting('crm.work_end', tenant))
    days = {int(day) for day in get_setting('crm.work_days', tenant)}
    if opens >= closes or not days:
        return start + timedelta(minutes=minutes)
    moment = timezone.localtime(start)
    holidays = set(Holiday.objects.filter(
        branch__isnull=True, date__range=(moment.date(), moment.date() + timedelta(days=60))).values_list('date', flat=True))
    left = timedelta(minutes=minutes)
    for _ in range(400):
        day = moment.date()
        opening = timezone.make_aware(datetime.combine(day, opens))
        closing = timezone.make_aware(datetime.combine(day, closes))
        if day.weekday() in days and day not in holidays and moment < closing:
            moment = max(moment, opening)
            if moment + left <= closing:
                return moment + left
            left -= closing - moment
        moment = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min))
    return moment

