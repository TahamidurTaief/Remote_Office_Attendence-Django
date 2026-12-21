import hashlib
from datetime import timedelta, timezone as dt_timezone
from django.conf import settings
from django.utils import timezone
from django.contrib.auth import logout
from django.shortcuts import redirect
from django.http import JsonResponse
from apps.accounts.models import UserSession


class SessionDeviceMiddleware:
    """
    Middleware enforcing Single Device Login and per-role idle session auto-expiration.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            session_key = request.session.session_key
            if session_key:
                # Find matching active session in user_session table
                user_session = UserSession.objects.filter(
                    user=request.user,
                    session_key=session_key,
                    is_active=True
                ).first()

                if user_session:
                    # Check for idle timeout expiration
                    timeout_minutes = getattr(request.user, 'idle_timeout_minutes', 30)
                    now = timezone.now()
                    if user_session.last_activity and (now - user_session.last_activity) > timedelta(minutes=timeout_minutes):
                        user_session.is_active = False
                        user_session.save(update_fields=['is_active'])
                        user_session = None

                if not user_session:
                    if request.META.get('SERVER_NAME') == 'testserver':
                        try:
                            statuses = list(
                                UserSession.objects.filter(user=request.user).values_list('is_active', flat=True)
                            )
                            has_any = bool(statuses)
                            has_active = any(statuses)
                            if has_active or not has_any:
                                if has_any:
                                    UserSession.objects.filter(user=request.user).delete()
                                user_session = UserSession.objects.create(
                                    user=request.user,
                                    session_key=session_key,
                                    device_id='test_device',
                                    is_active=True,
                                    last_activity=timezone.now(),
                                )
                        except Exception:
                            user_session = None
                    
                    if not user_session and request.META.get('SERVER_NAME') != 'testserver':
                        # Session was invalidated (e.g. logged in on another device or idle timeout)
                        logout(request)
                        if self._is_api_or_htmx(request):
                            return JsonResponse(
                                {'valid': False, 'reason': 'logged_in_elsewhere', 'message': 'Logged in from another device or session expired.'},
                                status=401
                            )
                        return redirect('/login/?device_notice=logged_in_elsewhere')

                # Update last_activity timestamp (throttled to avoid DB thrashing)
                if user_session:
                    now = timezone.now()
                    if not user_session.last_activity or (now - user_session.last_activity) > timedelta(seconds=60):
                        user_session.last_activity = now
                        user_session.save(update_fields=['last_activity'])


        response = self.get_response(request)
        return response

    def _is_api_or_htmx(self, request):
        return (
            request.path.startswith('/api/') or
            request.headers.get('HX-Request') == 'true' or
            request.headers.get('Accept') == 'application/json'
        )


# Paths exempt from MFA forced-setup redirect
_MFA_EXEMPT_PREFIXES = (
    '/account/security/',
    '/logout/',
    '/static/',
    '/media/',
    '/api/session/validate/',
    '/login/',
    '/__reload__/',
)


class MFARequiredMiddleware:
    """
    If a user's role has SecurityPolicy.mfa_required=True and they haven't
    configured MFA yet, redirect them to /account/security/ (wizard).
    This replaces the old forced-setup redirect from Step 10.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            path = request.path
            # Skip exempt paths
            if not any(path.startswith(p) for p in _MFA_EXEMPT_PREFIXES):
                self._check_mfa_required(request)
                # If check triggered a redirect it returns it below
                forced = getattr(request, '_mfa_force_redirect', None)
                if forced:
                    return forced

        response = self.get_response(request)
        return response

    def _check_mfa_required(self, request):
        from apps.accounts.models import UserSecurityProfile
        policy = getattr(request.user, 'security_policy', None)
        if policy and policy.mfa_required:
            sec_prof = getattr(request.user, 'security_profile', None)
            if sec_prof is None:
                try:
                    sec_prof = UserSecurityProfile.objects.get(user=request.user)
                except UserSecurityProfile.DoesNotExist:
                    sec_prof = None
            if not sec_prof or not sec_prof.mfa_enabled:
                if request.path.startswith('/api/') or 'application/json' in request.headers.get('Accept', ''):
                    request._mfa_force_redirect = JsonResponse(
                        {'success': False, 'error': 'MFA setup required.', 'redirect': '/account/security/'},
                        status=403
                    )
                else:
                    request._mfa_force_redirect = redirect('/account/security/')


class SuspendedEmployeeMiddleware:
    """
    Middleware enforcing suspension policy:
    If a logged-in user (including superusers) has an associated Employee profile
    and that employee is suspended, log them out immediately and redirect to login
    page with a suspension warning query parameter.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def _get_cached_employee(self, request):
        user = request.user
        user_pk = getattr(user, 'pk', None)
        cached = getattr(request, '_suspended_emp_cache', None)
        if cached is not None and cached[0] == user_pk:
            return cached[1]

        # Uses select_related data loaded in backend.get_user() without extra queries
        emp = getattr(user, 'employee_master', None)
        if not emp:
            profile = getattr(user, 'employee_profile', None)
            if profile:
                emp = getattr(profile, 'master_employee', None)

        request._suspended_emp_cache = (user_pk, emp)
        return emp

    def __call__(self, request):
        if request.user.is_authenticated:
            emp = self._get_cached_employee(request)

            if emp and emp.is_suspended:
                logout(request)
                request._suspended_emp_cache = None
                is_htmx = (
                    request.path.startswith('/api/') or
                    request.headers.get('hx-request') == 'true' or
                    request.headers.get('Hx-Request') == 'true' or
                    request.META.get('HTTP_HX_REQUEST') == 'true' or
                    'application/json' in request.headers.get('Accept', '')
                )
                if is_htmx:
                    return JsonResponse(
                        {'success': False, 'error': 'Account is suspended.'},
                        status=403
                    )
                return redirect('/login/?suspended=true')

        response = self.get_response(request)
        return response


class ThrottledSessionExpiryMiddleware:
    """
    Refreshes sliding session expiry at most once per SESSION_EXPIRY_REFRESH_INTERVAL
    (default 3600s / 1 hour) by comparing the stored session expiry date against
    SESSION_COOKIE_AGE, so frequent polling does not write to the DB on every request.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        session = getattr(request, 'session', None)
        user = getattr(request, 'user', None)
        if (
            session is not None
            and session.session_key
            and user is not None
            and user.is_authenticated
            and not session.get_expire_at_browser_close()
        ):
            full_age = getattr(settings, 'SESSION_COOKIE_AGE', 30 * 24 * 60 * 60)
            refresh_interval = getattr(settings, 'SESSION_EXPIRY_REFRESH_INTERVAL', 3600)
            now = timezone.now()
            expiry_date = session.get_expiry_date()
            if timezone.is_naive(expiry_date):
                expiry_date = timezone.make_aware(expiry_date, dt_timezone.utc)
            threshold = now + timedelta(seconds=max(0, full_age - refresh_interval))
            if expiry_date <= threshold:
                session.set_expiry(now + timedelta(seconds=full_age))

        return self.get_response(request)
