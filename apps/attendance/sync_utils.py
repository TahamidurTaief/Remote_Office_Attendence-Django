import datetime
from django.conf import settings
from django.utils import timezone

DEFAULT_MAX_FUTURE_SKEW_SECONDS = 300
DEFAULT_CLOCK_SKEW_REVIEW_SECONDS = 600


class ClientTimeValidationError(ValueError):
    """Raised when a supplied client_event_time is malformed, in the future, or outside the offline window."""


def get_max_future_skew_seconds():
    """Return configured forward clock-skew tolerance in seconds (non-negative)."""
    raw = getattr(settings, 'ATTENDANCE_CLIENT_TIME_MAX_FUTURE_SKEW_SECONDS', DEFAULT_MAX_FUTURE_SKEW_SECONDS)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_MAX_FUTURE_SKEW_SECONDS


def get_clock_skew_review_threshold_seconds():
    """Return configured threshold (seconds) above which client/server time gap flags an attendance review."""
    minutes_raw = getattr(settings, 'ATTENDANCE_CLIENT_TIME_SKEW_REVIEW_MINUTES', None)
    if minutes_raw is not None:
        try:
            return max(0, int(float(minutes_raw) * 60))
        except (TypeError, ValueError):
            pass
    raw = getattr(settings, 'ATTENDANCE_CLIENT_TIME_SKEW_REVIEW_SECONDS', DEFAULT_CLOCK_SKEW_REVIEW_SECONDS)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_CLOCK_SKEW_REVIEW_SECONDS


def detect_clock_skew(client_time, server_time):
    """Return (is_flagged, gap_seconds, threshold_seconds) comparing client_time and server_time."""
    threshold = get_clock_skew_review_threshold_seconds()
    if client_time is None or server_time is None:
        return False, 0, threshold
    c_utc = (
        client_time.astimezone(datetime.timezone.utc)
        if timezone.is_aware(client_time)
        else timezone.make_aware(client_time, datetime.timezone.utc)
    )
    s_utc = (
        server_time.astimezone(datetime.timezone.utc)
        if timezone.is_aware(server_time)
        else timezone.make_aware(server_time, datetime.timezone.utc)
    )
    gap_seconds = int(abs((s_utc - c_utc).total_seconds()))
    return gap_seconds > threshold, gap_seconds, threshold


def validate_client_time(client_time_str, max_age_seconds=259200, max_future_skew_seconds=None):
    """
    Validates an optional ISO8601 client_event_time string and normalizes it to aware UTC:
    - Absent / blank (None or empty string) -> returns None.
    - Supplied but malformed, ahead of server UTC by more than max_future_skew_seconds (default 300s),
      or older than max_age_seconds (default 72h) -> raises ClientTimeValidationError.
    - Returns the raw validated aware-UTC datetime so original client evidence is preserved.
    """
    if client_time_str is None:
        return None
    if isinstance(client_time_str, str) and not client_time_str.strip():
        return None
    if not isinstance(client_time_str, str):
        raise ClientTimeValidationError('Invalid client_event_time format.')

    raw = client_time_str.strip()
    if raw.endswith('Z'):
        raw = raw[:-1] + '+00:00'

    try:
        dt = datetime.datetime.fromisoformat(raw)
    except ValueError:
        raise ClientTimeValidationError('Invalid client_event_time format.')

    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    dt = dt.astimezone(datetime.timezone.utc)

    now = timezone.now()
    if max_future_skew_seconds is None:
        skew_seconds = get_max_future_skew_seconds()
    else:
        skew_seconds = max(0, int(max_future_skew_seconds))

    if dt > now + datetime.timedelta(seconds=skew_seconds):
        raise ClientTimeValidationError('client_event_time cannot be in the future.')

    if (now - dt).total_seconds() > max_age_seconds:
        raise ClientTimeValidationError(
            'client_event_time is older than the allowed 72-hour offline sync window.'
        )

    return dt


def parse_and_validate_client_time(client_time_str, max_age_seconds=259200):
    """
    Backwards-compatible wrapper returning None when client_time_str is absent or invalid.
    """
    try:
        return validate_client_time(client_time_str, max_age_seconds=max_age_seconds)
    except ClientTimeValidationError:
        return None
