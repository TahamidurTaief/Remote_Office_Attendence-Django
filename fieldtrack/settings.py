import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

try:
    import environ
    env = environ.Env()
    _env_file = BASE_DIR / '.env'
    if _env_file.exists():
        environ.Env.read_env(str(_env_file))
except Exception:
    pass

def _parse_comma_separated(value, default=None):
    if value is None:
        return list(default) if default else []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [item.strip() for item in value.split(',') if item.strip()]
    return list(default) if default else []


def _parse_env_int(name, default):
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return int(val.strip())


def _parse_env_float(name, default):
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return float(val.strip())


# ── ENVIRONMENT & RUNTIME FLAGS ──────────────────────────────────────────────

_is_prod_db = bool(os.getenv('DATABASE_URL') or os.getenv('DB_HOST'))
DEBUG = os.getenv('DEBUG', 'False' if _is_prod_db else 'True').lower() in ('true', '1', 'yes')

SECRET_KEY = os.getenv('SECRET_KEY', 'django-insecure-development-only-key-fieldtrack-attendance-2026')

# Hosts Configuration (fail closed without '*' in production)
_env_allowed = _parse_comma_separated(os.getenv('ALLOWED_HOSTS'))
ALLOWED_HOSTS = _env_allowed if _env_allowed else (
    ['trackme.signtechlimited.com', 'localhost', '127.0.0.1', '*']
    if DEBUG else
    ['trackme.signtechlimited.com', 'localhost', '127.0.0.1']
)

# CSRF Trusted Origins
_default_csrf_origins = [
    'https://trackme.signtechlimited.com',
    'http://trackme.signtechlimited.com',
    'http://localhost:8000',
    'http://127.0.0.1:8000',
    'http://127.0.0.1',
    'http://localhost',
    'https://erp-signtech.taieflab.com',
    'http://erp-signtech.taieflab.com',
]
_env_csrf_origins = _parse_comma_separated(os.getenv('CSRF_TRUSTED_ORIGINS'))
CSRF_TRUSTED_ORIGINS = _env_csrf_origins if _env_csrf_origins else _default_csrf_origins

# Reverse Proxy SSL Header (For Traefik / Coolify / Nginx)
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True
USE_X_FORWARDED_PORT = True

# Custom CSRF failure view with stable error code & request ID for attendance/API
CSRF_FAILURE_VIEW = 'apps.attendance.csrf.csrf_failure_view'


# ── SECURITY HARDENING & HEADERS ─────────────────────────────────────────────

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = 'Lax'
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SECURE_REFERRER_POLICY = 'same-origin'

SECURE_SSL_REDIRECT = os.getenv('SECURE_SSL_REDIRECT', 'False').lower() in ('true', '1', 'yes')
SESSION_COOKIE_SECURE = os.getenv('SESSION_COOKIE_SECURE', 'False').lower() in ('true', '1', 'yes')
CSRF_COOKIE_SECURE = os.getenv('CSRF_COOKIE_SECURE', 'False').lower() in ('true', '1', 'yes')
SECURE_HSTS_SECONDS = _parse_env_int('SECURE_HSTS_SECONDS', 0)
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_HSTS_PRELOAD = False
TRUST_X_FORWARDED_FOR = os.getenv('TRUST_X_FORWARDED_FOR', 'False').lower() in ('true', '1', 'yes')

WEB_PUSH_PUBLIC_KEY = os.getenv('WEB_PUSH_PUBLIC_KEY', '')
WEB_PUSH_PRIVATE_KEY = os.getenv('WEB_PUSH_PRIVATE_KEY', '')
WEB_PUSH_SUBJECT = os.getenv('WEB_PUSH_SUBJECT', 'mailto:admin@fieldtrack.com')


# ── APPLICATION DEFINITION ───────────────────────────────────────────────────

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    
    # Third-party apps
    'django_tailwind_cli',
    'imagekit',
    'django_cotton',
    'django_browser_reload',
    
    # Local apps
    'apps.tenants',
    'apps.accounts',
    'apps.audit',
    'apps.employees',
    'apps.attendance',
    'apps.branches',
    'apps.staff',
    'apps.admin_panel',
    'apps.notifications',
    'apps.backups',
    'apps.leave',
    'apps.projects',
    'apps.schedule',
    'apps.expense',
    'apps.workflow',
    'apps.payroll',
]

MIDDLEWARE = [
    'django.middleware.gzip.GZipMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'apps.accounts.middleware.ThrottledSessionExpiryMiddleware',
    'apps.tenants.middleware.TenantMiddleware',
    'apps.audit.middleware.AuditRequestContextMiddleware',
    'apps.accounts.middleware.SuspendedEmployeeMiddleware',
    'apps.accounts.middleware.SessionDeviceMiddleware',
    'apps.accounts.middleware.MFARequiredMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

if DEBUG:
    MIDDLEWARE.insert(3, 'django_browser_reload.middleware.BrowserReloadMiddleware')


ROOT_URLCONF = 'fieldtrack.urls'

_TEMPLATE_LOADERS = [
    'django_cotton.cotton_loader.Loader',
    'django.template.loaders.filesystem.Loader',
    'django.template.loaders.app_directories.Loader',
]

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': False,
        'OPTIONS': {
            'loaders': [
                ('django.template.loaders.cached.Loader', _TEMPLATE_LOADERS),
            ] if not DEBUG else _TEMPLATE_LOADERS,
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.template.context_processors.csrf',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'apps.accounts.context_processors.notifications',
                'apps.audit.context_processors.audit_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'fieldtrack.wsgi.application'


# ── DATABASE CONFIGURATION (POSTGRESQL / SQLITE HYBRID) ─────────────────────
DATABASE_URL = os.getenv('DATABASE_URL', '')
_sqlite_path = Path(os.getenv('SQLITE_PATH', str(BASE_DIR / 'db.sqlite3'))).resolve()
_sqlite_timeout = _parse_env_float('SQLITE_TIMEOUT', 20.0)

if DATABASE_URL:
    db_config = env.db_url_config(DATABASE_URL)
    # Only use DB_NAME if DATABASE_URL did not specify a database name
    if not db_config.get('NAME') and os.getenv('DB_NAME'):
        db_config['NAME'] = os.getenv('DB_NAME')
    DATABASES = {
        'default': db_config,
    }
    DATABASES['default']['CONN_MAX_AGE'] = _parse_env_int('DB_CONN_MAX_AGE', 600)
    # If sqlite file exists, make it accessible for data import/sync
    if _sqlite_path.exists():
        DATABASES['sqlite_source'] = {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': _sqlite_path,
            'OPTIONS': {
                'timeout': _sqlite_timeout,
            }
        }
elif os.getenv('DB_HOST'):
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('DB_NAME', 'trackme') or 'trackme',
            'USER': os.getenv('DB_USER', 'trackme') or 'trackme',
            'PASSWORD': os.getenv('DB_PASSWORD', ''),
            'HOST': os.getenv('DB_HOST'),
            'PORT': _parse_env_int('DB_PORT', 5432),
            'CONN_MAX_AGE': _parse_env_int('DB_CONN_MAX_AGE', 600),
        }
    }
    if _sqlite_path.exists():
        DATABASES['sqlite_source'] = {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': _sqlite_path,
            'OPTIONS': {
                'timeout': _sqlite_timeout,
            }
        }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': _sqlite_path,
            'OPTIONS': {
                'timeout': _sqlite_timeout,
            }
        }
    }

DEFAULT_TENANT_SLUG = os.getenv('DEFAULT_TENANT_SLUG', 'signtech')


# ── PASSWORD VALIDATION ──────────────────────────────────────────────────────

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# ── INTERNATIONALIZATION ─────────────────────────────────────────────────────

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Dhaka'  # Bangladesh Standard Time (UTC+6)
USE_I18N = True
USE_TZ = True

# Global Date and Datetime formats (d/m/y)
USE_L10N = False
DATE_FORMAT = 'd/m/Y'
SHORT_DATE_FORMAT = 'd/m/Y'
DATETIME_FORMAT = 'd/m/Y g:i A'
SHORT_DATETIME_FORMAT = 'd/m/Y g:i A'

# Maximum tolerated forward client clock skew for attendance timestamps (seconds).
ATTENDANCE_CLIENT_TIME_MAX_FUTURE_SKEW_SECONDS = _parse_env_int(
    'ATTENDANCE_CLIENT_TIME_MAX_FUTURE_SKEW_SECONDS', 300
)

# Clock-skew gap (seconds) between server time and client_event_time that flags an attendance record for review.
ATTENDANCE_CLIENT_TIME_SKEW_REVIEW_SECONDS = _parse_env_int(
    'ATTENDANCE_CLIENT_TIME_SKEW_REVIEW_SECONDS', 600
)

# Maximum hours after shift end that a non-overnight session remains open for normal checkout.
ATTENDANCE_MAX_CHECKOUT_AFTER_SHIFT_HOURS = _parse_env_int(
    'ATTENDANCE_MAX_CHECKOUT_AFTER_SHIFT_HOURS', 6
)

APPEND_SLASH = True


# ── STATIC & MEDIA STORAGE ───────────────────────────────────────────────────

STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage" if not DEBUG else "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

MEDIA_URL = '/media/'
_is_running_tests = 'test' in sys.argv or 'pytest' in sys.modules
if _is_running_tests:
    _test_media_dir = tempfile.mkdtemp(prefix='fieldtrack_test_media_')
    atexit.register(shutil.rmtree, _test_media_dir, ignore_errors=True)
    MEDIA_ROOT = Path(_test_media_dir).resolve()
else:
    MEDIA_ROOT = Path(os.getenv('MEDIA_ROOT', str(BASE_DIR / 'media'))).resolve()
FILE_UPLOAD_PERMISSIONS = 0o664
FILE_UPLOAD_DIRECTORY_PERMISSIONS = 0o775
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024  # 10 MB

try:
    os.makedirs(MEDIA_ROOT, exist_ok=True)
except OSError:
    pass

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# ── AUTHENTICATION & SESSIONS ────────────────────────────────────────────────

LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/login/'
SESSION_COOKIE_AGE = 30 * 24 * 60 * 60  # 30 days
SESSION_SAVE_EVERY_REQUEST = False
SESSION_EXPIRY_REFRESH_INTERVAL = 3600  # Refresh sliding expiry at most once per hour

AUTH_USER_MODEL = 'accounts.CustomUser'

AUTHENTICATION_BACKENDS = [
    'apps.accounts.backends.PhoneOrEmailBackend',
    'django.contrib.auth.backends.ModelBackend',
]


# ── TAILWIND & ASSET COMPILATION ─────────────────────────────────────────────

TAILWIND_CLI_VERSION = '3.4.13'
_cli_bin = 'tailwindcss-3.4.13.exe' if os.name == 'nt' else 'tailwindcss-3.4.13'
TAILWIND_CLI_PATH = BASE_DIR / '.django_tailwind_cli' / _cli_bin
TAILWIND_CLI_SRC_CSS = 'static/css/source.css'
TAILWIND_CLI_DIST_CSS = 'css/dist/styles.css'


# ── IMAGE PROCESSING & WORKING SCHEDULE ──────────────────────────────────────

IMAGEKIT_CACHEFILE_DIR = 'cache'
IMAGEKIT_HASH_FILENAMES = True
IMAGEKIT_CACHEFILE_NAMER = 'imagekit.cachefiles.namers.hash'

# Working days (Saturday to Thursday, Friday = 4 is excluded by default)
WORKING_DAYS = [0, 1, 2, 3, 5, 6]


# ── EMAIL CONFIGURATION ──────────────────────────────────────────────────────

def _parse_env_bool(name, default=False):
    val = os.getenv(name)
    if val is None:
        return default
    norm = val.strip().lower()
    if norm in ('true', '1', 'yes', 'on'):
        return True
    if norm in ('false', '0', 'no', 'off', ''):
        return False
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured(f"Invalid boolean value for {name}: {val!r}")


EMAIL_BACKEND = os.getenv('EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend') or 'django.core.mail.backends.smtp.EmailBackend'
EMAIL_HOST = os.getenv('EMAIL_HOST', 'smtp.gmail.com') or 'smtp.gmail.com'
EMAIL_PORT = _parse_env_int('EMAIL_PORT', 587)
EMAIL_USE_TLS = _parse_env_bool('EMAIL_USE_TLS', default=True)
EMAIL_USE_SSL = _parse_env_bool('EMAIL_USE_SSL', default=False)
if EMAIL_USE_TLS and EMAIL_USE_SSL:
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured("EMAIL_USE_TLS and EMAIL_USE_SSL cannot both be True.")
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')
EMAIL_TIMEOUT = _parse_env_int('EMAIL_TIMEOUT', 10)
DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL', 'noreply@fieldtrack.com') or 'noreply@fieldtrack.com'
TAIEFLAB_LOGO_PATH = os.getenv('TAIEFLAB_LOGO_PATH', '')


# ── DJANGO COTTON & MULTI-TENANCY ────────────────────────────────────────────

COTTON_SNAKE_CASED_NAMES = False

TENANCY_ENABLED = True
TENANT_UI_ENABLED = False
DEFAULT_TENANT_SLUG = 'signtech'


# ── DJANGO DEBUG TOOLBAR CONFIGURATION ───────────────────────────────────────

ENABLE_DEBUG_TOOLBAR = (
    os.getenv('ENABLE_DEBUG_TOOLBAR', 'True').lower() in ('true', '1', 'yes')
    and not _is_running_tests
)

if DEBUG and ENABLE_DEBUG_TOOLBAR:
    INSTALLED_APPS.append('debug_toolbar')
    
    # DebugToolbarMiddleware immediately following SecurityMiddleware
    sec_idx = MIDDLEWARE.index('django.middleware.security.SecurityMiddleware')
    MIDDLEWARE.insert(sec_idx + 1, 'debug_toolbar.middleware.DebugToolbarMiddleware')
    
    INTERNAL_IPS = ['127.0.0.1', 'localhost', '::1']
    
    # Docker gateway resolution
    container_ips = os.getenv('CONTAINER_IPS', '')
    if container_ips:
        for ip in container_ips.split(','):
            parts = ip.strip().split('.')
            if len(parts) == 4:
                parts[3] = '1'
                INTERNAL_IPS.append('.'.join(parts))

    DEBUG_TOOLBAR_CONFIG = {
        'ROOT_TAG_EXTRA_ATTRS': 'hx-preserve',
        'SHOW_COLLAPSED': True,
        'INTERCEPT_REDIRECTS': False,
        'SHOW_TOOLBAR_CALLBACK': lambda request: (
            DEBUG and ENABLE_DEBUG_TOOLBAR
            and not request.headers.get('HX-Request')
            and not request.headers.get('X-Requested-With')
            and request.META.get('REMOTE_ADDR') in INTERNAL_IPS
        ),
    }

