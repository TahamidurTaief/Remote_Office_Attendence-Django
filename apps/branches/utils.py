import math


def validate_coordinates(lat_val, lng_val, treat_zero_pair_as_unconfigured=True):
    """
    Validate a WGS84 (latitude, longitude) pair without truthiness checks.
    Returns (is_valid: bool, lat: float | None, lng: float | None, status: str).
    status is one of: 'valid', 'missing', 'incomplete', 'unconfigured', 'invalid'.
    """
    lat_missing = lat_val is None or (isinstance(lat_val, str) and lat_val.strip() == '')
    lng_missing = lng_val is None or (isinstance(lng_val, str) and lng_val.strip() == '')
    if lat_missing and lng_missing:
        return False, None, None, 'missing'
    if lat_missing or lng_missing:
        return False, None, None, 'incomplete'
    if isinstance(lat_val, bool) or isinstance(lng_val, bool):
        return False, None, None, 'invalid'

    try:
        lat = float(lat_val)
        lng = float(lng_val)
    except (TypeError, ValueError):
        return False, None, None, 'invalid'

    if not (math.isfinite(lat) and math.isfinite(lng)):
        return False, None, None, 'invalid'

    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return False, None, None, 'invalid'

    if treat_zero_pair_as_unconfigured and lat == 0.0 and lng == 0.0:
        return False, None, None, 'unconfigured'

    return True, lat, lng, 'valid'


def validate_radius_meters(radius_val):
    """Validate geofence radius as a positive integer in meters."""
    if radius_val is None or isinstance(radius_val, bool):
        return False, None
    if isinstance(radius_val, str):
        raw = radius_val.strip()
        if not raw:
            return False, None
        try:
            radius_float = float(raw)
        except ValueError:
            return False, None
        if not math.isfinite(radius_float) or not radius_float.is_integer():
            return False, None
        radius = int(radius_float)
    elif isinstance(radius_val, int):
        radius = radius_val
    elif isinstance(radius_val, float):
        if not math.isfinite(radius_val) or not radius_val.is_integer():
            return False, None
        radius = int(radius_val)
    else:
        try:
            radius = int(radius_val)
        except (TypeError, ValueError):
            return False, None

    if radius <= 0:
        return False, None
    return True, radius


def build_google_maps_url(lat, lng):
    """Build a Google Maps URL only from validated coordinates."""
    ok, v_lat, v_lng, _ = validate_coordinates(lat, lng)
    if not ok:
        return None
    return f"https://www.google.com/maps?q={v_lat:.6f},{v_lng:.6f}"


def haversine(lat1, lon1, lat2, lon2):
    """
    Calculate great-circle distance in meters between two WGS84 points.
    Returns distance in meters (unrounded float), or None if coordinates are missing/invalid/(0,0).
    """
    ok1, f_lat1, f_lon1, _ = validate_coordinates(lat1, lon1)
    ok2, f_lat2, f_lon2, _ = validate_coordinates(lat2, lon2)
    if not (ok1 and ok2):
        return None

    R = 6371000.0  # Earth radius in meters
    phi1 = math.radians(f_lat1)
    phi2 = math.radians(f_lat2)
    delta_phi = math.radians(f_lat2 - f_lat1)
    delta_lambda = math.radians(f_lon2 - f_lon1)

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    )
    a = min(1.0, max(0.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return R * c


def is_within_geofence(lat, lng, branch, radius_meters=None):
    """
    Calculate distance between employee GPS location and branch office location.
    Returns (is_within: bool, distance_meters: Optional[float]).
    If branch, coordinates, or radius are missing/invalid, returns (False, None).
    """
    if not branch or not getattr(branch, 'is_active', True):
        return False, None

    ok_branch, b_lat, b_lng, _ = validate_coordinates(
        getattr(branch, 'latitude', None),
        getattr(branch, 'longitude', None),
    )
    if not ok_branch:
        return False, None

    ok_radius, radius = validate_radius_meters(
        radius_meters if radius_meters is not None else getattr(branch, 'radius_meters', None)
    )
    if not ok_radius:
        return False, None

    distance = haversine(b_lat, b_lng, lat, lng)
    if distance is None:
        return False, None

    return distance <= radius, distance


def resolve_employee_office(employee):
    """
    Resolve an employee's authoritative assigned office using canonical_branch semantics.
    Never substitutes another active branch, nearest branch, or global fallback.
    """
    if not employee:
        return {
            'branch': None,
            'branch_id': None,
            'branch_name': None,
            'status': 'missing_assignment',
            'is_usable': False,
            'latitude': None,
            'longitude': None,
            'radius_meters': None,
            'maps_url': None,
            'message': 'Office proximity unavailable—no employee profile found.',
        }

    master = getattr(employee, 'master_employee', None)
    if master and getattr(master, 'branch_id', None):
        branch = master.branch
    else:
        branch = getattr(employee, 'branch', None)

    if not branch:
        return {
            'branch': None,
            'branch_id': None,
            'branch_name': None,
            'status': 'missing_assignment',
            'is_usable': False,
            'latitude': None,
            'longitude': None,
            'radius_meters': None,
            'maps_url': None,
            'message': 'Office proximity unavailable—no office branch is assigned.',
        }

    if not getattr(branch, 'is_active', True):
        return {
            'branch': branch,
            'branch_id': branch.id,
            'branch_name': branch.name,
            'status': 'inactive_branch',
            'is_usable': False,
            'latitude': None,
            'longitude': None,
            'radius_meters': None,
            'maps_url': None,
            'message': f'Office proximity unavailable—assigned office "{branch.name}" is inactive.',
        }

    ok_coords, b_lat, b_lng, _ = validate_coordinates(branch.latitude, branch.longitude)
    ok_radius, radius = validate_radius_meters(branch.radius_meters)
    if not ok_coords or not ok_radius:
        return {
            'branch': branch,
            'branch_id': branch.id,
            'branch_name': branch.name,
            'status': 'invalid_coordinates',
            'is_usable': False,
            'latitude': None,
            'longitude': None,
            'radius_meters': radius if ok_radius else None,
            'maps_url': None,
            'message': 'Office proximity unavailable—office location needs configuration.',
        }

    return {
        'branch': branch,
        'branch_id': branch.id,
        'branch_name': branch.name,
        'status': 'valid',
        'is_usable': True,
        'latitude': b_lat,
        'longitude': b_lng,
        'radius_meters': radius,
        'maps_url': build_google_maps_url(b_lat, b_lng),
        'message': '',
    }


def serialize_office_config(office_info):
    """Return a JSON-serializable office configuration dict preserving null vs 0.0."""
    return {
        'branch_id': office_info.get('branch_id'),
        'branch_name': office_info.get('branch_name'),
        'status': office_info.get('status'),
        'is_usable': bool(office_info.get('is_usable')),
        'latitude': office_info.get('latitude'),
        'longitude': office_info.get('longitude'),
        'radius_meters': office_info.get('radius_meters'),
        'maps_url': office_info.get('maps_url'),
        'message': office_info.get('message') or '',
    }


def get_cached_branches():
    from django.core.cache import cache
    from .models import Branch
    branches = cache.get('active_branches')
    if branches is None:
        branches = list(Branch.objects.all().order_by('name'))
        cache.set('active_branches', branches, 300)
    return branches
