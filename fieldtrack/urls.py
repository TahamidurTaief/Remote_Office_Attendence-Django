from django.contrib import admin
from django.contrib.auth.decorators import login_required
from django.urls import path, include
from django.conf import settings
from django.views.generic import TemplateView
from django.contrib.staticfiles.storage import staticfiles_storage
from django.http import JsonResponse, HttpResponse
import json
import logging
import os
import re
import environ
from apps.admin_panel import views as admin_panel_views
from apps.crm.api import InboundHealth, InboundLeads

env = environ.Env()
logger = logging.getLogger(__name__)

_FALLBACK_MANIFEST = {
    "id": "com.signtech.fieldtrack",
    "name": "Signtech Track",
    "short_name": "Signtech",
    "description": "Smart Attendance & Field Workforce Management",
    "lang": "en",
    "dir": "ltr",
    "start_url": "/staff/home/",
    "scope": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#0F172A",
    "theme_color": "#1877F2",
    "categories": ["business", "productivity"],
    "icons": [],
}


def manifest_view(request):
    """Serve the Web App Manifest from the single-source static/manifest.json."""
    manifest_path = os.path.join(settings.BASE_DIR, 'static', 'manifest.json')
    try:
        with open(manifest_path, 'r', encoding='utf-8') as f:
            manifest = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        logger.warning("Failed to load %s (%s); serving fallback manifest.", manifest_path, exc)
        manifest = _FALLBACK_MANIFEST
    return JsonResponse(manifest)

def _resolve_sw_static_urls(content):
    """Resolve unhashed /static/... paths in sw.js to WhiteNoise manifest URLs when available."""
    from django.contrib.staticfiles.storage import staticfiles_storage

    def _replace_static_url(match):
        raw_url = match.group(0)
        rel_path = raw_url[len("'/static/"):-1]
        try:
            resolved = staticfiles_storage.url(rel_path)
            return f"'{resolved}'"
        except Exception:
            return raw_url

    return re.sub(r"'/static/[^']+'", _replace_static_url, content)


def sw_view(request):
    sw_path = os.path.join(settings.BASE_DIR, 'static', 'js', 'sw.js')
    try:
        with open(sw_path, 'r', encoding='utf-8') as f:
            content = _resolve_sw_static_urls(f.read())
        response = HttpResponse(content, content_type='application/javascript')
    except FileNotFoundError:
        response = HttpResponse('// Service worker', content_type='application/javascript')
    # SW must never be cached by the browser — only the SW runtime manages its own updates.
    # Without no-store, Chrome/WebView may hold the old worker for up to 24 h.
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate'
    response['Service-Worker-Allowed'] = '/'
    return response


def offline_view(request):
    """Render branded offline fallback page for Service Worker precaching."""
    from django.shortcuts import render
    return render(request, 'offline.html')

def assetlinks_view(request):
    """
    Digital Asset Links for TWA verification.
    REQUIRED for the Android app to open full-screen (no address bar).
    Supports comma-separated SHA-256 fingerprints in TWA_SHA256_FINGERPRINT
    (e.g. upload key + Google Play App Signing key).
    """
    raw_value = env('TWA_SHA256_FINGERPRINT', default='')
    fingerprints = []
    seen = set()
    for part in raw_value.split(','):
        fp = part.strip().upper()
        if not fp or 'REPLACE_WITH' in fp:
            continue
        if fp not in seen:
            seen.add(fp)
            fingerprints.append(fp)

    if not fingerprints:
        logger.warning(
            "TWA_SHA256_FINGERPRINT is not configured or contains only placeholders. "
            "Android TWA Digital Asset Links verification will fail until real SHA-256 fingerprint(s) are set."
        )

    data = [{
        "relation": ["delegate_permission/common.handle_all_urls"],
        "target": {
            "namespace": "android_app",
            "package_name": "bd.com.athome.attendence.twa",
            "sha256_cert_fingerprints": fingerprints,
        }
    }]
    return JsonResponse(data, safe=False)


def favicon_view(request):
    fav_path = os.path.join(settings.BASE_DIR, 'static', 'favicon.ico')
    if os.path.exists(fav_path):
        with open(fav_path, 'rb') as f:
            return HttpResponse(f.read(), content_type='image/x-icon')
    return HttpResponse(status=204)


urlpatterns = [
    path('ui/context-menu/', login_required(TemplateView.as_view(template_name='partials/context_menu_panel.html')), name='context_menu_panel'),
    path('admin/', admin.site.urls),
    path('', include('apps.accounts.urls')),
    path('audit/', include('apps.audit.urls')),
    path('branches/', include('apps.branches.urls')),
    path('employees/', include('apps.employees.urls')),
    path('attendance/', include('apps.attendance.urls')),
    path('staff/', include('apps.staff.urls')),
    path('admin-panel/', include('apps.admin_panel.urls')),
    path('dashboard/', admin_panel_views.RoleBasedDashboardView.as_view(), name='dashboard'),
    path('notifications/', include('apps.notifications.urls')),
    path('announcements/', include('apps.announcements.urls')),
    path('backups/', include('apps.backups.urls')),
    path('leave/', include('apps.leave.urls')),
    path('projects/', include('apps.projects.urls')),
    path('schedule/', include('apps.schedule.urls')),
    path('expense/', include('apps.expense.urls')),
    path('payroll/', include('apps.payroll.urls')),
    path('tenants/', include('apps.tenants.urls')),
    path('settings/', include('apps.tenants.settings_urls')),
    path('crm/', include('apps.crm.urls')),
    path('api/crm/inbound/leads/', InboundLeads.as_view(), name='crm_inbound_leads'),
    path('api/crm/inbound/health/', InboundHealth.as_view(), name='crm_inbound_health'),
    
    # PWA URLs served from root
    path('manifest.json', manifest_view, name='manifest'),
    path('sw.js', sw_view, name='sw'),
    path('offline.html', offline_view, name='offline'),
    path('favicon.ico', favicon_view, name='favicon'),

    # Digital Asset Links — required for TWA full-screen verification
    path('.well-known/assetlinks.json', assetlinks_view, name='assetlinks'),
]

from django.conf.urls.static import static
from django.urls import re_path
import re
from fieldtrack.media_access import protected_media_view

media_prefix = settings.MEDIA_URL.lstrip('/')
urlpatterns += [
    re_path(rf'^{re.escape(media_prefix)}(?P<path>.*)$', protected_media_view, name='protected_media'),
]

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    urlpatterns += [path('__reload__/', include('django_browser_reload.urls'))]
    if getattr(settings, 'ENABLE_DEBUG_TOOLBAR', False):
        urlpatterns.insert(0, path('__debug__/', include('debug_toolbar.urls')))
