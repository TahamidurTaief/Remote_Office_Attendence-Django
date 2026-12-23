import ipaddress
from copy import deepcopy
from uuid import UUID

from django.conf import settings
from django.forms.models import model_to_dict
from django.utils import timezone


SENSITIVE_KEYS = {
    "password",
    "password_hash",
    "mfa_secret",
    "token",
    "api_key",
    "private_key",
    "session_secret",
    "backup_codes",
    "workspace_password_hash",
    "pin_hash",
}

MASKED_KEYS = {
    "bank_account",
    "national_id",
    "nid",
}

EXCLUDED_MODEL_FIELDS = {"created_at", "updated_at"}


def mask_value(value):
    if value in (None, ""):
        return value
    text = str(value)
    if len(text) <= 4:
        return "*" * len(text)
    return f"{text[:2]}{'*' * max(len(text) - 4, 1)}{text[-2:]}"


def sanitize_value(key, value):
    lowered = str(key).lower()
    if lowered in SENSITIVE_KEYS or any(part in lowered for part in ("password", "secret", "token", "key")):
        return "[REDACTED]"
    if lowered in MASKED_KEYS or any(part in lowered for part in ("bank", "nid", "national_id")):
        return mask_value(value)
    if isinstance(value, dict):
        return {sub_key: sanitize_value(sub_key, sub_val) for sub_key, sub_val in value.items()}
    if isinstance(value, list):
        return [sanitize_value(key, item) for item in value]
    return value


def normalize_value(value):
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (set, tuple)):
        return [normalize_value(item) for item in value]
    if isinstance(value, list):
        return [normalize_value(item) for item in value]
    if isinstance(value, dict):
        return {key: normalize_value(val) for key, val in value.items()}
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "pk"):
        return value.pk
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def serialize_instance(instance):
    data = model_to_dict(instance)
    data["pk"] = instance.pk
    for field in instance._meta.fields:
        if field.name in data or field.name in EXCLUDED_MODEL_FIELDS:
            continue
        data[field.name] = getattr(instance, field.name, None)
    cleaned = {}
    for key, value in data.items():
        if key in EXCLUDED_MODEL_FIELDS:
            continue
        cleaned[key] = sanitize_value(key, normalize_value(value))
    return cleaned


def diff_snapshots(before, after):
    before = before or {}
    after = after or {}
    changed = {}
    for key in sorted(set(before.keys()) | set(after.keys())):
        if before.get(key) != after.get(key):
            changed[key] = {
                "before": deepcopy(before.get(key)),
                "after": deepcopy(after.get(key)),
            }
    return changed


_PROXY_NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7"))


def _is_internal(text):
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return any(address in net for net in _PROXY_NETWORKS if net.version == address.version)


def get_trusted_client_ip(request):
    """The visitor's address, which the visitor cannot choose.

    X-Forwarded-For counts only when the request reached us through a proxy on our own network. The proxy adds the
    address it saw at the end, so the last outside address is the real one; anything before it was sent by the visitor.
    TRUST_X_FORWARDED_FOR=True takes the first address instead, for a chain of proxies that rewrites the header.
    """
    if not request or not hasattr(request, "META"):
        return ""
    remote = request.META.get("REMOTE_ADDR") or ""
    hops = [hop.strip() for hop in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if hop.strip()]
    if hops and getattr(settings, "TRUST_X_FORWARDED_FOR", False):
        return hops[0]
    if hops and _is_internal(remote):
        for hop in reversed(hops):
            if not _is_internal(hop):
                return hop if _is_address(hop) else remote
        return hops[0] if _is_address(hops[0]) else remote
    return remote


def _is_address(text):
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


get_request_ip = get_trusted_client_ip


def get_request_device(request):
    if not request or not getattr(request, "user", None) or not request.user.is_authenticated:
        return ""
    session_key = getattr(request.session, "session_key", "")
    from apps.accounts.models import UserSession

    sess = UserSession.objects.filter(user=request.user, session_key=session_key, is_active=True).first()
    if not sess:
        return request.META.get("HTTP_USER_AGENT", "")[:255]
    return sess.device_display_name[:255]


def to_expiry_timestamp(seconds):
    return (timezone.now() + timezone.timedelta(seconds=seconds)).isoformat()
