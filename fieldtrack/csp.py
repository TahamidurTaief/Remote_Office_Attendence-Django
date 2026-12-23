"""Content-Security-Policy.

Two headers are sent:

* An enforced policy that blocks third-party scripts, plugins, framing, foreign
  form targets and ``<base>`` hijacking. Inline code stays allowed because
  existing templates use inline handlers and Alpine evaluates expressions.
* A report-only policy without inline scripts, which shows in the browser
  console what still has to move to static files before it can be enforced.
"""
from django.conf import settings

_COMMON = {
    'default-src': "'self'",
    'style-src': "'self' 'unsafe-inline'",
    'img-src': "'self' data: blob: https://*.tile.openstreetmap.org",
    'font-src': "'self' data:",
    'connect-src': "'self' https://nominatim.openstreetmap.org",
    'media-src': "'self' blob: data:",
    'worker-src': "'self' blob:",
    'manifest-src': "'self'",
    'frame-src': "'self' blob:",
    'object-src': "'none'",
    'base-uri': "'self'",
    'form-action': "'self'",
    'frame-ancestors': "'none'",
}


def build_policy(script_src):
    return '; '.join(f'{name} {value}' for name, value in {**_COMMON, 'script-src': script_src}.items())


ENFORCED = build_policy("'self' 'unsafe-inline' 'unsafe-eval'")
REPORT_ONLY = build_policy("'self' 'unsafe-eval'")


class ContentSecurityPolicyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.get('Content-Type', '').startswith('text/html'):
            response.headers.setdefault('Content-Security-Policy', ENFORCED)
            if getattr(settings, 'CSP_REPORT_ONLY_STRICT', False):
                response.headers.setdefault('Content-Security-Policy-Report-Only', REPORT_ONLY)
        return response
