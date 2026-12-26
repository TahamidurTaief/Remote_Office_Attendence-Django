import io
import json
import uuid
import datetime
import decimal
from django.utils import timezone
from django.db import transaction
from django.db.models import Q
from apps.attendance.models import Attendance, AttendanceLocation
from zoneinfo import ZoneInfo
from apps.attendance.sync_utils import (
    ClientTimeValidationError,
    detect_clock_skew,
    get_max_future_skew_seconds,
    parse_and_validate_client_time,
    validate_client_time,
)

BD_TZ = ZoneInfo('Asia/Dhaka')
from apps.branches.utils import is_within_geofence, resolve_employee_office, serialize_office_config
from apps.notifications.utils import notify_admins
from apps.employees.models import EmployeeProfile


import math
import logging

logger = logging.getLogger(__name__)


def auto_close_past_sessions(employee=None, today=None):
    """
    Deprecated no-op: fabricated auto-closure is disabled.
    Past unclosed sessions remain open (check_out_time=NULL) for overnight
    checkout, offline retry, or authorized forgot-checkout/correction workflows.
    """
    return 0


def parse_and_validate_coordinates(lat_val, lng_val, accuracy_val=None, allow_missing_accuracy=False):
    """
    Parses and validates coordinates and positive GPS accuracy.
    - Both lat and lng absent/blank -> returns (0.0, 0.0, None, True) (missing).
    - Zero coordinates (0.0, 0.0) are valid when explicitly supplied.
    - Rejects booleans, non-finite (NaN, Inf), and out-of-range coordinates.
    - When allow_missing_accuracy=True (server-side legacy offline queue path only),
      absent/blank accuracy returns None (honest unavailable) instead of 400 or 0.0.
    - Otherwise rejects missing, zero, negative, or non-finite accuracy with 400 error.
    Returns (lat: float, lng: float, accuracy: float | None, is_missing: bool).
    """
    lat_missing = lat_val is None or (isinstance(lat_val, str) and lat_val.strip() == '')
    lng_missing = lng_val is None or (isinstance(lng_val, str) and lng_val.strip() == '')
    if lat_missing and lng_missing:
        return 0.0, 0.0, None, True
    if lat_missing or lng_missing:
        raise AttendanceTransactionError('Both latitude and longitude are required.', 400)

    if isinstance(lat_val, bool) or isinstance(lng_val, bool):
        raise AttendanceTransactionError('Invalid coordinates format.', 400)

    try:
        lat = float(lat_val)
        lng = float(lng_val)
    except (TypeError, ValueError):
        raise AttendanceTransactionError('Invalid coordinates format.', 400)

    if not (math.isfinite(lat) and math.isfinite(lng)):
        raise AttendanceTransactionError('Non-finite coordinates are not allowed.', 400)

    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        raise AttendanceTransactionError('Coordinates out of valid geographic range.', 400)

    acc_missing = accuracy_val is None or (isinstance(accuracy_val, str) and accuracy_val.strip() == '')
    if acc_missing:
        if allow_missing_accuracy:
            return lat, lng, None, False
        raise AttendanceTransactionError('Valid positive GPS accuracy is required.', 400)

    if isinstance(accuracy_val, bool):
        raise AttendanceTransactionError('Valid positive GPS accuracy is required.', 400)

    try:
        acc = float(accuracy_val)
    except (TypeError, ValueError):
        raise AttendanceTransactionError('Valid positive GPS accuracy is required.', 400)

    if not math.isfinite(acc) or acc <= 0:
        raise AttendanceTransactionError('Valid positive GPS accuracy is required.', 400)

    return lat, lng, acc, False


def validate_location_capture_time(captured_at_raw, event_time, max_age_seconds=120):
    """
    Validates optional location_captured_at ISO8601 timestamp against the punch event_time
    (preserving offline capture-to-event comparison rather than upload time).
    - Absent / blank -> returns None (legacy compatibility).
    - Supplied but malformed, after event_time, or older than max_age_seconds -> raises 400.
    """
    if captured_at_raw is None:
        return None
    if isinstance(captured_at_raw, str) and not captured_at_raw.strip():
        return None
    if not isinstance(captured_at_raw, str):
        raise AttendanceTransactionError('Invalid location_captured_at format.', 400)

    raw = captured_at_raw.strip()
    if raw.endswith('Z'):
        raw = raw[:-1] + '+00:00'

    try:
        captured_dt = datetime.datetime.fromisoformat(raw)
    except ValueError:
        raise AttendanceTransactionError('Invalid location_captured_at format.', 400)

    if timezone.is_naive(captured_dt):
        captured_dt = timezone.make_aware(captured_dt, timezone.get_current_timezone())
    captured_dt = captured_dt.astimezone(datetime.timezone.utc)

    ref_event = event_time
    if timezone.is_naive(ref_event):
        ref_event = timezone.make_aware(ref_event, timezone.get_current_timezone())
    ref_event = ref_event.astimezone(datetime.timezone.utc)

    skew_seconds = get_max_future_skew_seconds()
    if captured_dt > ref_event + datetime.timedelta(seconds=skew_seconds):
        raise AttendanceTransactionError('Location capture time cannot be after event time.', 400)

    if (ref_event - captured_dt).total_seconds() > max_age_seconds:
        raise AttendanceTransactionError(
            f'Location fix is stale (captured more than {max_age_seconds}s before event).',
            400
        )

    return captured_dt


def _is_offline_queued_payload(data, client_time, offline_queued=None):
    """
    Determine whether a punch is processed as an offline-queued submission.

    Server-selected submission context (`offline_queued`) is authoritative.
    Client-supplied flags (`submission_mode`, `is_offline_queued`) are untrusted
    assertions, not proof of offline capture: direct online endpoints pass
    `offline_queued=False` and always use server time regardless of client flags
    or `client_event_time` presence.

    Validated bulk-sync and legacy queue callers pass `offline_queued=True`,
    which honors a validated `client_time` (falling back to server time when
    `client_time` is absent). When `offline_queued` is omitted (`None`) by
    internal callers, presence of a validated `client_time` determines offline
    handling.
    """
    if offline_queued is not None:
        return bool(offline_queued) and client_time is not None
    return client_time is not None


def _resolve_punch_event_timing(data, offline_queued=None):
    """
    Resolve authoritative aware-UTC event_time, preserved raw client_event_time,
    synced_at, and Asia/Dhaka local session date.
    """
    client_event_time_str = data.get('client_event_time')
    try:
        client_time = validate_client_time(client_event_time_str)
    except ClientTimeValidationError as exc:
        raise AttendanceTransactionError(str(exc), 400)

    server_now = timezone.now().astimezone(datetime.timezone.utc)
    if _is_offline_queued_payload(data, client_time, offline_queued=offline_queued):
        event_time = min(client_time, server_now)
        synced_at = server_now
    else:
        event_time = server_now
        synced_at = None

    today = timezone.localdate(event_time, BD_TZ)
    return event_time, client_time, synced_at, today


def _record_clock_skew_review(attendance, employee, user, event_kind, client_time, server_time):
    """
    When |server_time - client_time| exceeds the configurable review threshold, flag
    attendance.needs_time_review=True (without silently shifting timestamps) and record
    both timestamps on AttendanceAuditLog and AttendanceActivityLog.
    """
    if client_time is None or server_time is None:
        return False

    flagged, gap_seconds, threshold_seconds = detect_clock_skew(client_time, server_time)
    if not flagged:
        return False

    from apps.attendance.models import AttendanceActivityLog, AttendanceAuditLog

    if not getattr(attendance, 'needs_time_review', False):
        attendance.needs_time_review = True
        if getattr(attendance, 'pk', None):
            attendance.save(update_fields=['needs_time_review'])

    c_utc = client_time.astimezone(datetime.timezone.utc) if timezone.is_aware(client_time) else timezone.make_aware(client_time, datetime.timezone.utc)
    s_utc = server_time.astimezone(datetime.timezone.utc) if timezone.is_aware(server_time) else timezone.make_aware(server_time, datetime.timezone.utc)
    c_local = timezone.localtime(c_utc, BD_TZ).strftime('%Y-%m-%d %I:%M:%S %p')
    s_local = timezone.localtime(s_utc, BD_TZ).strftime('%Y-%m-%d %I:%M:%S %p')

    try:
        AttendanceAuditLog.objects.create(
            attendance=attendance,
            action='time_check_flag',
            old_check_in_time=attendance.check_in_time,
            old_check_out_time=attendance.check_out_time,
            old_status=attendance.status,
            new_check_in_time=attendance.check_in_time,
            new_check_out_time=attendance.check_out_time,
            new_status=attendance.status,
            reason=(
                f"Clock skew on {event_kind}: client_event_time={c_utc.isoformat()} ({c_local}), "
                f"server_time={s_utc.isoformat()} ({s_local}), gap={gap_seconds}s > threshold={threshold_seconds}s"
            ),
            changed_by=user,
        )
    except Exception:
        logger.warning("Failed to write AttendanceAuditLog for time_check_flag on Attendance#%s", getattr(attendance, 'pk', None))

    try:
        _safe_create_with_seq_retry(
            AttendanceActivityLog,
            employee=employee,
            action='time_check_flag',
            description=(
                f"Time Check flagged on {event_kind}: client={c_local}, "
                f"server={s_local} (gap {gap_seconds}s > {threshold_seconds}s)"
            ),
        )
    except Exception:
        pass
    return True


def _safe_notify_admins(employee, notif_type, location=''):
    """Guarded notification callback executed after transaction commit."""
    try:
        notify_admins(employee, notif_type, location=location)
    except Exception as exc:
        logger.warning(
            "Guarded notification dispatch failed for employee %s (%s): %s",
            getattr(employee, 'id', None),
            notif_type,
            exc
        )

class AttendanceTransactionError(Exception):
    def __init__(self, message, status_code=400, payload=None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload or {}


def _sync_pg_sequence_for_model(model):
    """Synchronize PostgreSQL serial/identity sequence to MAX(id) if out of sync."""
    from django.db import connection
    try:
        if 'postgresql' in connection.settings_dict.get('ENGINE', ''):
            table = model._meta.db_table
            pk_col = model._meta.pk.column
            with connection.cursor() as cursor:
                cursor.execute(f"""
                    SELECT setval(
                        pg_get_serial_sequence('{table}', '{pk_col}'),
                        GREATEST((SELECT COALESCE(MAX({pk_col}), 1) FROM {table}), 1),
                        (SELECT MAX({pk_col}) IS NOT NULL FROM {table})
                    );
                """)
    except Exception:
        pass


def _safe_create_with_seq_retry(model, **kwargs):
    """
    Creates a model instance inside a savepoint. If a duplicate key error occurs
    specifically on the primary key sequence, synchronizes the sequence and retries.
    Never alters sync_uuid or resets sequences for non-pk unique conflicts.
    """
    from django.db import transaction, IntegrityError
    try:
        with transaction.atomic():
            return model.objects.create(**kwargs)
    except IntegrityError as e:
        err_msg = str(e).lower()
        if '_pkey' in err_msg or ('duplicate key' in err_msg and 'sync_uuid' not in err_msg):
            _sync_pg_sequence_for_model(model)
            with transaction.atomic():
                return model.objects.create(**kwargs)
        raise e

def validate_uploaded_photo(photo):
    """
    Validates uploaded photo:
    - Checks file size <= 10MB
    - Checks content_type is an allowed image type
    - Inspects and verifies actual image header/bytes with PIL,
      ensuring client MIME headers are not spoofed and photo is not corrupted.
    """
    if not photo:
        return
    allowed_types = ['image/jpeg', 'image/jpg', 'image/png', 'image/webp']
    if getattr(photo, 'content_type', None) not in allowed_types:
        raise AttendanceTransactionError('Invalid file type. Only images allowed.', 400)
    if photo.size > 10 * 1024 * 1024:
        raise AttendanceTransactionError('Photo too large. Max 10MB allowed.', 400)

    try:
        from PIL import Image as PILImage
        pos = photo.tell() if hasattr(photo, 'tell') else 0
        if hasattr(photo, 'seek'):
            photo.seek(0)
        img = PILImage.open(photo)
        img.verify()
        if (img.format or '').lower() not in ('jpeg', 'png', 'webp'):
            raise AttendanceTransactionError('Invalid image format.', 400)
        if hasattr(photo, 'seek'):
            photo.seek(pos)
    except AttendanceTransactionError:
        raise
    except Exception:
        raise AttendanceTransactionError('Invalid or corrupted image file.', 400)


def _transcode_photo_to_webp(photo):
    """
    Transcode an uploaded image to EXIF-oriented, max-1280px WebP bytes (method=0)
    outside DB row locks so Attendance.save() skips slow synchronous pilkit re-encoding.
    """
    if not photo:
        return None
    from PIL import Image as PILImage, ImageOps
    pos = photo.tell() if hasattr(photo, 'tell') else 0
    if hasattr(photo, 'seek'):
        photo.seek(0)
    try:
        with PILImage.open(photo) as img:
            img = ImageOps.exif_transpose(img)
            if max(img.size) > 1280:
                img.thumbnail((1280, 1280), PILImage.Resampling.LANCZOS)
            if img.mode not in ('RGB', 'RGBA'):
                img = img.convert('RGB')
            out = io.BytesIO()
            img.save(out, format='WEBP', quality=80, method=0)
    except Exception:
        raise AttendanceTransactionError('Invalid or corrupted image file.', 400)
    finally:
        if hasattr(photo, 'seek'):
            photo.seek(pos)
    return out.getvalue()


def _save_prepared_webp(model_cls, field_name, prepared_photo_bytes, target_date):
    """Save pre-transcoded WebP bytes to field storage and return (storage, saved_name)."""
    from django.core.files.base import ContentFile
    storage = model_cls._meta.get_field(field_name).storage
    rel_path = f"attendance/photos/{target_date:%Y/%m/%d}/{uuid.uuid4().hex}.webp"
    saved_name = storage.save(rel_path, ContentFile(prepared_photo_bytes))
    return storage, saved_name


def _cleanup_stored_photo(storage, saved_name):
    """Best-effort delete of stored WebP file if the enclosing DB transaction rolls back."""
    if saved_name and storage is not None:
        try:
            storage.delete(saved_name)
        except Exception:
            pass


def _parse_positive_int_id(raw_value, error_message='Invalid attendance session target.'):
    """Parse strict positive integer IDs or digit strings; reject bools, floats, <= 0, and non-digits."""
    if isinstance(raw_value, bool):
        raise AttendanceTransactionError(error_message, 400)
    if isinstance(raw_value, int):
        if raw_value <= 0:
            raise AttendanceTransactionError(error_message, 400)
        return raw_value
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        if not stripped or not stripped.isdigit():
            raise AttendanceTransactionError(error_message, 400)
        parsed = int(stripped)
        if parsed <= 0:
            raise AttendanceTransactionError(error_message, 400)
        return parsed
    raise AttendanceTransactionError(error_message, 400)


def _validate_sync_uuid(raw_sync_uuid):
    """Validate optional sync_uuid and return a UUID instance or None."""
    if raw_sync_uuid is None:
        return None
    if isinstance(raw_sync_uuid, uuid.UUID):
        return raw_sync_uuid
    if isinstance(raw_sync_uuid, str):
        stripped = raw_sync_uuid.strip()
        if not stripped:
            return None
        try:
            return uuid.UUID(stripped)
        except (TypeError, ValueError):
            raise AttendanceTransactionError('Invalid sync_uuid format.', 400)
    raise AttendanceTransactionError('Invalid sync_uuid format.', 400)


def _is_admin_or_hr(user):
    """Unified check for admin/HR policy override capability."""
    from apps.accounts.engine import PermissionEngine
    from apps.accounts.models import DataScope
    from apps.attendance.scoping import permission_scope
    return (
        user.is_superuser
        or PermissionEngine.evaluate(user, 'attendance.override').allowed
        # Every employee holds attendance.edit for their own records; that must not switch the policy off.
        or permission_scope(user, 'attendance.edit') not in (None, DataScope.OWN)
        or getattr(user, 'role', '') in ('admin', 'hr', 'system_owner', 'super_admin')
    )


def _validate_active_employee_actor(user):
    """Validate that user has an active, authorized, non-suspended employee profile."""
    from apps.attendance.schedule_utils import _SCHEDULE_REQUEST_CACHE
    req_cache = _SCHEDULE_REQUEST_CACHE.get()
    user_id = getattr(user, 'pk', None)
    if req_cache is not None and user_id is not None and user_id in req_cache['actors']:
        return req_cache['actors'][user_id]

    from apps.attendance.views import check_role, get_employee

    employee = get_employee(user)
    if not employee:
        raise AttendanceTransactionError('Employee profile not found.', 403)
    if not employee.is_active:
        raise AttendanceTransactionError('Employee profile is inactive.', 403)
    if not check_role(user):
        raise AttendanceTransactionError('Unauthorized role.', 403)

    master = getattr(user, 'employee_master', None)
    if not master and hasattr(user, 'employee_profile') and user.employee_profile.master_employee:
        master = user.employee_profile.master_employee
    if master and (master.is_suspended or master.business_status == 'suspended'):
        raise AttendanceTransactionError('Account is suspended.', 403)
    if req_cache is not None and user_id is not None:
        req_cache['actors'][user_id] = employee
    return employee


def _resolve_project(emp_locked, project_id, today):
    """Resolve explicit authorized project or infer default assigned/branch project."""
    from apps.projects.models import Project, ProjectTask
    from django.db.models import Q

    if project_id:
        pk = _parse_positive_int_id(project_id, 'Invalid project ID.')
        project = Project.objects.filter(pk=pk).first()
        if not project:
            raise AttendanceTransactionError('Project not found.', 400)
        is_authorized = (
            (emp_locked.branch_id and project.branch_id == emp_locked.branch_id)
            or Project.objects.filter(pk=pk).filter(
                Q(project_managers=emp_locked) | Q(site_engineers=emp_locked) | Q(project_members=emp_locked)
            ).exists()
            or ProjectTask.objects.filter(project_id=pk, responsible_person=emp_locked).exists()
        )
        if not is_authorized:
            raise AttendanceTransactionError('You are not authorized for the selected project.', 403)
        return project

    try:
        from apps.attendance.schedule_utils import _SCHEDULE_REQUEST_CACHE
        req_cache = _SCHEDULE_REQUEST_CACHE.get()
        proj_key = (emp_locked.pk, today)
        if req_cache is not None and proj_key in req_cache['default_projects']:
            return req_cache['default_projects'][proj_key]

        project = Project.objects.filter(Q(project_managers=emp_locked) | Q(site_engineers=emp_locked)).first()
        if not project:
            task = ProjectTask.objects.filter(
                responsible_person=emp_locked, planned_start__lte=today, planned_finish__gte=today
            ).first()
            if task:
                project = task.project
        if not project and emp_locked.branch:
            project = Project.objects.filter(branch=emp_locked.branch).first()
        if req_cache is not None:
            req_cache['default_projects'][proj_key] = project
        return project
    except Exception:
        return None


class AttendanceTransactionService:
    @staticmethod
    def check_in(user, data, photo=None, validate_photo=True, allow_missing_accuracy=False, offline_queued=None):
        from apps.attendance.views import get_attendance_policy

        employee = _validate_active_employee_actor(user)

        sync_uuid = _validate_sync_uuid(data.get('sync_uuid'))
        prepared_photo_bytes = None
        if photo:
            validate_uploaded_photo(photo)
            prepared_photo_bytes = _transcode_photo_to_webp(photo)

        saved_photo_name = None
        with transaction.atomic():
            emp_locked = (
                EmployeeProfile.objects.select_related(
                    'master_employee',
                    'master_employee__branch',
                    'master_employee__branch__schedule',
                    'branch',
                    'branch__schedule',
                )
                .select_for_update(of=('self',))
                .get(pk=employee.pk)
            )
            if not emp_locked.is_active:
                raise AttendanceTransactionError('Employee profile is inactive.', 403)

            if sync_uuid:
                existing = Attendance.objects.filter(sync_uuid=sync_uuid).first()
                if existing:
                    if existing.employee_id != emp_locked.pk or existing.attendance_type != 'check_in':
                        raise AttendanceTransactionError('Invalid idempotency key for this employee.', 400)
                    ci_loc = existing.locations.filter(event='check_in').first()
                    existing_address = ci_loc.address if ci_loc else (existing.site_address or '')
                    return {
                        'success': True,
                        'session_id': existing.id,
                        'type': existing.type,
                        'status': existing.status,
                        'address': existing_address
                    }

            event_time, client_time, synced_at, today = _resolve_punch_event_timing(
                data, offline_queued=offline_queued
            )

            policy = get_attendance_policy(emp_locked)

            from .schedule_utils import (
                get_pending_forgot_checkout_session_ids,
                is_session_open_for_event,
                resolve_checkout_window,
            )
            open_sessions = list(
                Attendance.objects.filter(
                    employee=emp_locked,
                    attendance_type='check_in',
                    check_out_time__isnull=True,
                    is_expired=False,
                ).order_by('-check_in_time')[:10]
            )
            active_session = next(
                (s for s in open_sessions if is_session_open_for_event(s, event_time, employee=emp_locked, local_today=today)),
                None,
            )

            shift_snapshot_kwargs = {}
            win = resolve_checkout_window(event_time, employee=emp_locked)
            if getattr(policy, 'shift_lifecycle_enforced', False):
                if win['resolved']:
                    shift_snapshot_kwargs = {
                        'shift_date': win['shift_date'],
                        'shift_start_time': win['shift_start_at'].timetz().replace(tzinfo=None),
                        'shift_end_time': win['shift_end_at'].timetz().replace(tzinfo=None),
                        'shift_timezone': timezone.get_current_timezone_name(),
                        'checkout_deadline_at': win['checkout_deadline_at'],
                        'shift_policy_version': policy.shift_policy_version,
                    }
            elif win['resolved'] and win.get('is_overnight'):
                shift_snapshot_kwargs = {'shift_date': win['shift_date']}

            if active_session:
                if sync_uuid and str(active_session.sync_uuid) == str(sync_uuid):
                    ci_loc = active_session.locations.filter(event='check_in').first()
                    existing_address = ci_loc.address if ci_loc else (active_session.site_address or '')
                    return {
                        'success': True,
                        'session_id': active_session.id,
                        'type': active_session.type,
                        'status': active_session.status,
                        'address': existing_address
                    }
                raise AttendanceTransactionError('You are already checked in. Please check out first.', 400)

            if open_sessions:
                pending_ids = get_pending_forgot_checkout_session_ids(open_sessions)
                blocking_unresolved = next(
                    (s for s in open_sessions if s.id not in pending_ids),
                    None,
                )
                if blocking_unresolved is not None:
                    raise AttendanceTransactionError(
                        'You have an unresolved previous check-in session. Please submit a forgot-checkout request.',
                        409,
                        payload={
                            'unresolved_session_id': blocking_unresolved.id,
                            'code': 'UNRESOLVED_PREVIOUS_SESSION',
                        },
                    )

            from django.conf import settings
            require_gps = getattr(settings, 'REQUIRE_GPS', True)

            lat, lng, acc_val, is_gps_missing = parse_and_validate_coordinates(
                data.get('latitude'),
                data.get('longitude'),
                data.get('accuracy'),
                allow_missing_accuracy=allow_missing_accuracy,
            )
            if not is_gps_missing:
                validate_location_capture_time(data.get('location_captured_at'), event_time)
            note = data.get('note', '')
            address = data.get('address', '')

            is_exception = False
            gps_quality = 'good'
            is_gps_poor = False

            if not is_gps_missing and acc_val is not None and policy.max_gps_accuracy_meters and acc_val > policy.max_gps_accuracy_meters:
                is_gps_poor = True

            is_admin_or_hr = _is_admin_or_hr(user)

            if is_gps_missing:
                gps_quality = 'missing'
                if policy.gps_required == 'required' and not is_admin_or_hr:
                    raise AttendanceTransactionError('GPS location is required for attendance.', 400)
                else:
                    is_exception = True
                    note = f"{note} [POLICY EXCEPTION: GPS location missing]".strip()
            elif is_gps_poor:
                gps_quality = 'poor'
                if policy.gps_required == 'required' and not is_admin_or_hr:
                    raise AttendanceTransactionError(
                        f'GPS accuracy ({int(acc_val)}m) exceeds maximum allowed limit ({policy.max_gps_accuracy_meters}m).',
                        400
                    )
                else:
                    is_exception = True
                    note = f"{note} [POLICY EXCEPTION: Poor GPS accuracy {int(acc_val)}m]".strip()

            if validate_photo and policy.photo_required and not photo and not is_admin_or_hr:
                raise AttendanceTransactionError('Photo is required for attendance.', 400)

            office = resolve_employee_office(emp_locked)
            branch = office.get('branch')

            # Detect stale open-page office configuration without trusting client distance
            exp_branch_raw = data.get('expected_branch_id')
            exp_lat_raw = data.get('expected_office_lat')
            exp_lng_raw = data.get('expected_office_lng')
            exp_rad_raw = data.get('expected_office_radius')
            has_expected_snapshot = any(
                v is not None and str(v).strip() != ''
                for v in (exp_branch_raw, exp_lat_raw, exp_lng_raw, exp_rad_raw)
            )
            if has_expected_snapshot:
                try:
                    exp_branch_id = int(exp_branch_raw) if exp_branch_raw not in (None, '') else None
                    exp_rad = int(exp_rad_raw) if exp_rad_raw not in (None, '') else None
                    exp_lat = float(exp_lat_raw) if exp_lat_raw not in (None, '') else None
                    exp_lng = float(exp_lng_raw) if exp_lng_raw not in (None, '') else None
                except (TypeError, ValueError):
                    raise AttendanceTransactionError(
                        'Office location configuration has changed. Proximity has been refreshed—please review and retry.',
                        409,
                        payload={'office_config': serialize_office_config(office)},
                    )
                lat_mismatch = (
                    (exp_lat is None) != (office['latitude'] is None)
                    or (exp_lat is not None and abs(exp_lat - office['latitude']) > 1e-5)
                )
                lng_mismatch = (
                    (exp_lng is None) != (office['longitude'] is None)
                    or (exp_lng is not None and abs(exp_lng - office['longitude']) > 1e-5)
                )
                if (
                    exp_branch_id != office['branch_id']
                    or exp_rad != office['radius_meters']
                    or lat_mismatch
                    or lng_mismatch
                ):
                    raise AttendanceTransactionError(
                        'Office location configuration has changed. Proximity has been refreshed—please review and retry.',
                        409,
                        payload={'office_config': serialize_office_config(office)},
                    )

            attendance_type = data.get('type', '')
            if attendance_type not in ('office', 'field'):
                attendance_type = 'field'
                if not is_gps_missing and office['is_usable']:
                    within_geofence, _ = is_within_geofence(float(lat), float(lng), branch)
                    if within_geofence:
                        attendance_type = 'office'

            is_outside_geofence = False
            enforce_geofence = not policy.allow_outside_geofence or policy.geofencing_policy != 'disabled'
            should_block = (policy.geofencing_policy == 'block')
            if not is_gps_missing and enforce_geofence:
                if office['is_usable']:
                    within_geofence, distance = is_within_geofence(float(lat), float(lng), branch)
                    if not within_geofence:
                        is_outside_geofence = True
                        dist_label = f'{int(distance)} meters' if distance is not None else 'an unknown distance'
                        dist_short = f'{int(distance)}m' if distance is not None else 'unknown distance'
                        if should_block and not is_admin_or_hr:
                            raise AttendanceTransactionError(
                                f'Geofence validation failed. You are outside the office radius by {dist_label}.',
                                400
                            )
                        else:
                            is_exception = True
                            warning_msg = f" [POLICY EXCEPTION: Checked in {dist_short} outside geofence GEOFENCE WARNING]"
                            note = f"{note}{warning_msg}".strip()
                else:
                    if should_block and not is_admin_or_hr:
                        raise AttendanceTransactionError(office['message'], 400)
                    is_exception = True
                    note = f"{note} [POLICY EXCEPTION: {office['message']}]".strip()

            from .schedule_utils import is_employee_holiday
            eff_shift_date = shift_snapshot_kwargs.get('shift_date') or today
            is_holiday = is_employee_holiday(emp_locked, eff_shift_date)

            if is_holiday:
                status = 'holiday_attendance'
                if not policy.allow_holiday_attendance:
                    is_exception = True
                    warning_msg = " [POLICY EXCEPTION: Holiday attendance not allowed]"
                    note = f"{note}{warning_msg}".strip()
            else:
                first_checkin_today = Attendance.objects.filter(
                    Q(shift_date=eff_shift_date) | Q(shift_date__isnull=True, date=eff_shift_date),
                    employee=emp_locked,
                    attendance_type='check_in',
                    is_expired=False
                ).order_by('check_in_time').first()

                if first_checkin_today is None:
                    from .schedule_utils import get_branch_schedule, calculate_attendance_status
                    schedule = get_branch_schedule(emp_locked)
                    status = calculate_attendance_status(
                        event_time,
                        schedule,
                        shift_date=eff_shift_date,
                        is_holiday=False,
                    )
                else:
                    status = 'on_time'

            project = _resolve_project(emp_locked, data.get('project') or data.get('project_id'), today)

            photo_arg = photo
            photo_storage = None
            if prepared_photo_bytes is not None:
                photo_storage, saved_photo_name = _save_prepared_webp(
                    Attendance, 'photo', prepared_photo_bytes, today
                )
                photo_arg = saved_photo_name

            try:
                attendance = _safe_create_with_seq_retry(
                    Attendance,
                    employee=emp_locked,
                    project=project,
                    date=today,
                    check_in_time=event_time,
                    type=attendance_type,
                    attendance_type='check_in',
                    status=status,
                    note=note,
                    photo=photo_arg,
                    is_policy_exception=is_exception,
                    is_outside_geofence=is_outside_geofence,
                    gps_quality=gps_quality,
                    sync_uuid=sync_uuid or uuid.uuid4(),
                    client_event_time=client_time,
                    synced_at=synced_at,
                    **shift_snapshot_kwargs,
                )

                _safe_create_with_seq_retry(
                    AttendanceLocation,
                    attendance=attendance,
                    event='check_in',
                    latitude=float(lat),
                    longitude=float(lng),
                    address=address,
                    accuracy=float(acc_val) if acc_val is not None else None,
                    timestamp=event_time,
                    sync_uuid=uuid.uuid4(),
                    client_event_time=client_time,
                    synced_at=synced_at
                )

                notif_type = 'late' if status == 'late' else 'check_in'
                transaction.on_commit(lambda: _safe_notify_admins(emp_locked, notif_type, location=address))

                from apps.attendance.models import AttendanceActivityLog, AttendanceAbsentLog, AttendanceCoverageRecord
                if synced_at is not None:
                    cov = AttendanceCoverageRecord.objects.filter(employee=emp_locked, date=today).first()
                    if cov and cov.coverage_state == 'complete':
                        cov.coverage_state = 'reconciled_late_offline'
                        cov.attestation_source = 'late_offline_sync'
                        cov.save(update_fields=['coverage_state', 'attestation_source', 'updated_at'])
                    if AttendanceAbsentLog.objects.filter(employee=emp_locked, date=today).exists():
                        try:
                            _safe_create_with_seq_retry(
                                AttendanceActivityLog,
                                employee=emp_locked,
                                action='late_offline_reconciliation',
                                description=f"Late offline check-in synced for {today} after prior absence log; manual financial reconciliation required.",
                            )
                        except Exception:
                            pass

                try:
                    _safe_create_with_seq_retry(
                        AttendanceActivityLog,
                        employee=emp_locked,
                        action='check_in',
                        description=f"Checked In at {timezone.localtime(event_time, BD_TZ).strftime('%I:%M %p')}"
                    )
                except Exception:
                    pass

                _record_clock_skew_review(
                    attendance,
                    emp_locked,
                    user,
                    'check_in',
                    client_time,
                    synced_at or timezone.now(),
                )

                return {
                    'success': True,
                    'session_id': attendance.id,
                    'type': attendance_type,
                    'status': status,
                    'address': address
                }
            except Exception:
                _cleanup_stored_photo(photo_storage, saved_photo_name)
                raise

    @staticmethod
    def check_out(user, data, photo=None, validate_photo=True, allow_missing_accuracy=False, offline_queued=None):
        from apps.attendance.views import get_attendance_policy

        employee = _validate_active_employee_actor(user)

        sync_uuid = _validate_sync_uuid(data.get('sync_uuid'))
        prepared_photo_bytes = None
        if photo:
            validate_uploaded_photo(photo)
            prepared_photo_bytes = _transcode_photo_to_webp(photo)

        saved_photo_name = None

        raw_session_id = data.get('session_id')
        raw_attendance_id = data.get('attendance_id')
        has_session_id = raw_session_id is not None and raw_session_id != ''
        has_attendance_id = raw_attendance_id is not None and raw_attendance_id != ''

        target_session_pk = None
        if has_session_id:
            target_session_pk = _parse_positive_int_id(raw_session_id)
        if has_attendance_id:
            att_pk = _parse_positive_int_id(raw_attendance_id)
            if target_session_pk is not None and target_session_pk != att_pk:
                raise AttendanceTransactionError('Conflicting attendance session targets.', 400)
            target_session_pk = att_pk

        raw_dep_sync_uuid = (
            data.get('depends_on_sync_uuid')
            or data.get('check_in_sync_uuid')
            or data.get('parent_sync_uuid')
        )
        dep_uuid_obj = None
        if raw_dep_sync_uuid is not None and str(raw_dep_sync_uuid).strip() != '':
            try:
                dep_uuid_obj = uuid.UUID(str(raw_dep_sync_uuid).strip())
            except (TypeError, ValueError):
                raise AttendanceTransactionError('Invalid check-in dependency reference.', 400)

        with transaction.atomic():
            emp_locked = (
                EmployeeProfile.objects.select_related(
                    'master_employee',
                    'master_employee__branch',
                    'master_employee__branch__schedule',
                    'branch',
                    'branch__schedule',
                )
                .select_for_update(of=('self',))
                .get(pk=employee.pk)
            )
            if not emp_locked.is_active:
                raise AttendanceTransactionError('Employee profile is inactive.', 403)

            if sync_uuid:
                existing_loc = AttendanceLocation.objects.filter(sync_uuid=sync_uuid).select_related('attendance__employee').first()
                if existing_loc:
                    if existing_loc.attendance.employee_id != emp_locked.pk or existing_loc.event != 'check_out':
                        raise AttendanceTransactionError('Invalid idempotency key for this operation.', 400)
                    if target_session_pk is not None and target_session_pk != existing_loc.attendance_id:
                        raise AttendanceTransactionError('Conflicting retry target for existing checkout.', 400)
                    if dep_uuid_obj is not None:
                        dep_att = Attendance.objects.filter(
                            sync_uuid=dep_uuid_obj,
                            employee=emp_locked,
                            attendance_type='check_in',
                            is_expired=False
                        ).first()
                        if not dep_att or dep_att.id != existing_loc.attendance_id:
                            raise AttendanceTransactionError('Conflicting retry dependency for existing checkout.', 400)
                    return {
                        'success': True,
                        'session_id': existing_loc.attendance_id,
                        'total_hours': float(existing_loc.attendance.total_hours or 0.0)
                    }

            event_time, client_time, synced_at, today = _resolve_punch_event_timing(
                data, offline_queued=offline_queued
            )

            if target_session_pk is not None:
                attendance = Attendance.objects.filter(
                    pk=target_session_pk,
                    employee=emp_locked,
                    attendance_type='check_in',
                    is_expired=False
                ).select_for_update().first()
                if not attendance:
                    raise AttendanceTransactionError('Invalid attendance session target.', 400)
                if dep_uuid_obj is not None:
                    if attendance.sync_uuid == dep_uuid_obj:
                        dep_attendance = attendance
                    else:
                        dep_attendance = Attendance.objects.filter(
                            sync_uuid=dep_uuid_obj,
                            employee=emp_locked,
                            attendance_type='check_in',
                            is_expired=False
                        ).select_for_update().first()
                    if not dep_attendance or dep_attendance.id != attendance.id:
                        raise AttendanceTransactionError(
                            'Conflicting checkout session target and dependency reference.',
                            400
                        )
                if attendance.check_out_time is not None:
                    return {
                        'success': True,
                        'session_id': attendance.id,
                        'total_hours': float(attendance.total_hours or 0.0)
                    }
            elif dep_uuid_obj is not None:
                attendance = Attendance.objects.filter(
                    sync_uuid=dep_uuid_obj,
                    employee=emp_locked,
                    attendance_type='check_in',
                    is_expired=False
                ).select_for_update().first()
                if not attendance:
                    raise AttendanceTransactionError(
                        'Dependent check-in session is unresolved or unauthorized.',
                        400
                    )
                if attendance.check_out_time is not None:
                    return {
                        'success': True,
                        'session_id': attendance.id,
                        'total_hours': float(attendance.total_hours or 0.0)
                    }
            else:
                open_candidates = list(
                    Attendance.objects.filter(
                        employee=emp_locked,
                        attendance_type='check_in',
                        check_out_time__isnull=True,
                        check_in_time__lte=event_time,
                        is_expired=False
                    ).order_by('-check_in_time').select_for_update()
                )
                if len(open_candidates) == 1:
                    attendance = open_candidates[0]
                elif len(open_candidates) > 1:
                    # Disambiguate when stale historical sessions remain open alongside
                    # a single eligible session for event_time's date or shift window.
                    from .schedule_utils import is_session_open_for_event
                    eligible_candidates = [
                        s for s in open_candidates
                        if is_session_open_for_event(s, event_time, employee=emp_locked, local_today=today)
                    ]
                    if len(eligible_candidates) == 1:
                        attendance = eligible_candidates[0]
                    elif client_time is None:
                        raise AttendanceTransactionError(
                            'Multiple open check-in sessions found. Please specify session_id.',
                            400
                        )
                    else:
                        raise AttendanceTransactionError(
                            'Ambiguous open check-in sessions for offline checkout. Please specify session_id.',
                            400
                        )
                else:
                    attendance = None

            if not attendance:
                raise AttendanceTransactionError('No active check-in session found.', 400)

            policy = get_attendance_policy(emp_locked)

            from django.conf import settings
            require_gps = getattr(settings, 'REQUIRE_GPS', True)

            lat, lng, accuracy, is_gps_missing = parse_and_validate_coordinates(
                data.get('latitude'),
                data.get('longitude'),
                data.get('accuracy'),
                allow_missing_accuracy=allow_missing_accuracy,
            )
            if not is_gps_missing:
                validate_location_capture_time(data.get('location_captured_at'), event_time)
            address = data.get('address', '') or 'Location unavailable at check-out'

            is_admin_or_hr = _is_admin_or_hr(user)

            if is_gps_missing and (require_gps or (policy.gps_required == 'required' and not is_admin_or_hr)):
                raise AttendanceTransactionError('Location is required for attendance.', 400)

            if not is_gps_missing and accuracy is not None and policy.max_gps_accuracy_meters and accuracy > policy.max_gps_accuracy_meters:
                if policy.gps_required == 'required' and not is_admin_or_hr:
                    raise AttendanceTransactionError(
                        f'GPS accuracy ({int(accuracy)}m) exceeds maximum allowed limit ({policy.max_gps_accuracy_meters}m).',
                        400
                    )

            if validate_photo and policy.photo_required and not photo and not is_admin_or_hr:
                raise AttendanceTransactionError('Photo is required for attendance.', 400)

            if not attendance.check_in_time:
                raise AttendanceTransactionError('Malformed session: missing check-in time. Please submit an attendance correction request.', 400)

            from .schedule_utils import is_session_open_for_event
            if not is_session_open_for_event(attendance, event_time, employee=emp_locked, local_today=today):
                raise AttendanceTransactionError(
                    'Checkout window has expired. Please submit a forgot-checkout or attendance correction request instead.',
                    400,
                    payload={
                        'code': 'UNRESOLVED_PREVIOUS_SESSION',
                        'unresolved_session_id': attendance.id,
                    },
                )

            duration = event_time - attendance.check_in_time
            diff_seconds = duration.total_seconds()
            if diff_seconds < 0:
                raise AttendanceTransactionError('Check-out time cannot be earlier than check-in time.', 400)

            diff_hours = diff_seconds / 3600.0
            if diff_hours > 999.99:
                raise AttendanceTransactionError('Session duration exceeds system limits (999.99 hours). Please submit an attendance correction request for manual review.', 400)

            attendance.check_out_time = event_time
            attendance.total_hours = round(decimal.Decimal(str(diff_hours)), 2)

            from .schedule_utils import get_branch_schedule, apply_daily_overtime_shares, calculate_early_checkout
            schedule = get_branch_schedule(emp_locked)
            session_date = attendance.shift_date or attendance.date
            attendance.is_early_checkout = calculate_early_checkout(event_time, schedule, session_date)
            apply_daily_overtime_shares(
                emp_locked,
                session_date,
                schedule=schedule,
                target_session=attendance,
                save_siblings=True,
            )

            if client_time:
                attendance.client_event_time = client_time
                attendance.synced_at = synced_at

            photo_arg = photo
            photo_storage = None
            if prepared_photo_bytes is not None:
                photo_storage, saved_photo_name = _save_prepared_webp(
                    AttendanceLocation, 'event_photo', prepared_photo_bytes, today
                )
                photo_arg = saved_photo_name

            try:
                attendance.save()

                _safe_create_with_seq_retry(
                    AttendanceLocation,
                    attendance=attendance,
                    event='check_out',
                    latitude=float(lat),
                    longitude=float(lng),
                    address=address,
                    accuracy=float(accuracy) if accuracy is not None else None,
                    timestamp=event_time,
                    event_photo=photo_arg,
                    sync_uuid=sync_uuid or uuid.uuid4(),
                    client_event_time=client_time,
                    synced_at=synced_at,
                )

                transaction.on_commit(lambda: _safe_notify_admins(emp_locked, 'check_out', location=address))

                from apps.attendance.models import AttendanceActivityLog
                try:
                    _safe_create_with_seq_retry(
                        AttendanceActivityLog,
                        employee=emp_locked,
                        action='check_out',
                        description=f"Checked Out at {timezone.localtime(event_time, BD_TZ).strftime('%I:%M %p')}"
                    )
                except Exception:
                    pass

                _record_clock_skew_review(
                    attendance,
                    emp_locked,
                    user,
                    'check_out',
                    client_time,
                    synced_at or timezone.now(),
                )

                return {
                    'success': True,
                    'session_id': attendance.id,
                    'total_hours': float(attendance.total_hours)
                }
            except Exception:
                _cleanup_stored_photo(photo_storage, saved_photo_name)
                raise

    @staticmethod
    def field_visit(user, data, photo=None, validate_photo=True, allow_missing_accuracy=False, offline_queued=None):
        from apps.attendance.views import get_attendance_policy

        employee = _validate_active_employee_actor(user)

        sync_uuid = _validate_sync_uuid(data.get('sync_uuid'))
        prepared_photo_bytes = None
        if photo:
            validate_uploaded_photo(photo)
            prepared_photo_bytes = _transcode_photo_to_webp(photo)

        saved_photo_name = None
        with transaction.atomic():
            emp_locked = (
                EmployeeProfile.objects.select_related(
                    'master_employee',
                    'master_employee__branch',
                    'master_employee__branch__schedule',
                    'branch',
                    'branch__schedule',
                )
                .select_for_update(of=('self',))
                .get(pk=employee.pk)
            )
            if not emp_locked.is_active:
                raise AttendanceTransactionError('Employee profile is inactive.', 403)

            if sync_uuid:
                existing = Attendance.objects.filter(sync_uuid=sync_uuid).first()
                if existing:
                    if existing.employee_id != emp_locked.pk or existing.attendance_type != 'field_visit':
                        raise AttendanceTransactionError('Invalid idempotency key for this operation.', 400)
                    return {'success': True, 'session_id': existing.id}

            event_time, client_time, synced_at, today = _resolve_punch_event_timing(
                data, offline_queued=offline_queued
            )

            lat, lng, accuracy, is_gps_missing = parse_and_validate_coordinates(
                data.get('latitude'),
                data.get('longitude'),
                data.get('accuracy'),
                allow_missing_accuracy=allow_missing_accuracy,
            )
            if not is_gps_missing:
                validate_location_capture_time(data.get('location_captured_at'), event_time)
            address      = data.get('address', '')
            visit_title  = data.get('visit_title', '')
            client_name  = data.get('client_name', '')
            site_address = data.get('site_address', '')
            note         = data.get('note', '')

            policy = get_attendance_policy(emp_locked)
            from django.conf import settings
            require_gps = getattr(settings, 'REQUIRE_GPS', True)

            if is_gps_missing and require_gps:
                raise AttendanceTransactionError('Location is required.', 400)

            if not is_gps_missing and accuracy is not None and policy.max_gps_accuracy_meters and accuracy > policy.max_gps_accuracy_meters:
                if policy.gps_required == 'required':
                    raise AttendanceTransactionError(
                        f'GPS accuracy ({int(accuracy)}m) exceeds maximum allowed limit ({policy.max_gps_accuracy_meters}m).',
                        400
                    )

            if validate_photo and policy.photo_required and not photo:
                raise AttendanceTransactionError('Photo is required.', 400)

            project = _resolve_project(emp_locked, data.get('project') or data.get('project_id'), today)

            photo_arg = photo
            photo_storage = None
            if prepared_photo_bytes is not None:
                photo_storage, saved_photo_name = _save_prepared_webp(
                    Attendance, 'photo', prepared_photo_bytes, today
                )
                photo_arg = saved_photo_name

            try:
                attendance = _safe_create_with_seq_retry(
                    Attendance,
                    employee=emp_locked,
                    project=project,
                    date=today,
                    check_in_time=event_time,
                    type='field',
                    attendance_type='field_visit',
                    status='on_time',
                    visit_title=visit_title,
                    client_name=client_name,
                    site_address=site_address,
                    note=note,
                    photo=photo_arg,
                    sync_uuid=sync_uuid or uuid.uuid4(),
                    client_event_time=client_time,
                    synced_at=synced_at,
                )

                _safe_create_with_seq_retry(
                    AttendanceLocation,
                    attendance=attendance,
                    event='check_in',
                    latitude=float(lat),
                    longitude=float(lng),
                    address=address,
                    accuracy=float(accuracy) if accuracy is not None else None,
                    timestamp=event_time,
                    sync_uuid=uuid.uuid4(),
                    client_event_time=client_time,
                    synced_at=synced_at
                )

                transaction.on_commit(lambda: _safe_notify_admins(emp_locked, 'field_visit', location=site_address or address))

                from apps.attendance.models import AttendanceActivityLog
                try:
                    _safe_create_with_seq_retry(
                        AttendanceActivityLog,
                        employee=emp_locked,
                        action='field_visit',
                        description=f"Field visit recorded: {visit_title or client_name or 'Visit'}"
                    )
                except Exception:
                    pass

                _record_clock_skew_review(
                    attendance,
                    emp_locked,
                    user,
                    'field_visit',
                    client_time,
                    synced_at or timezone.now(),
                )

                return {
                    'success': True,
                    'session_id': attendance.id
                }
            except Exception:
                _cleanup_stored_photo(photo_storage, saved_photo_name)
                raise
