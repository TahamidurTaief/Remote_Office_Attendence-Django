"""Public endpoint for the websites. The only CRM address without login and CSRF check; the signature replaces both."""
import hashlib
import json
import logging

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from .services import inbound

logger = logging.getLogger(__name__)
LIMIT, WINDOW = 20, 60


def client_ip(request):
    from apps.audit.utils import get_trusted_client_ip
    return get_trusted_client_ip(request)


def too_many(*parts):
    name = 'crm-inbound:' + hashlib.sha256('|'.join(parts).encode()).hexdigest()
    cache.add(name, 0, WINDOW)
    try:
        return cache.incr(name) > LIMIT
    except ValueError:  # expired in between
        cache.set(name, 1, WINDOW)
        return False


def with_cors(request, response):
    origin = request.headers.get('Origin', '')
    if origin in settings.CRM_INBOUND_ORIGINS:
        response['Access-Control-Allow-Origin'] = origin
        response['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response['Access-Control-Allow-Headers'] = 'Content-Type, X-CRM-Key, X-CRM-Timestamp, X-CRM-Nonce, X-CRM-Signature, Idempotency-Key'
        response['Access-Control-Max-Age'] = '600'
    response['Vary'] = 'Origin'
    response['Cache-Control'] = 'no-store'
    return response


@method_decorator(csrf_exempt, name='dispatch')
class InboundLeads(View):
    http_method_names = ['post', 'options']

    def dispatch(self, request, *args, **kwargs):
        try:
            response = super().dispatch(request, *args, **kwargs)
        except inbound.Refused as error:
            body = {'error': 'invalid_fields', 'fields': error.code} if isinstance(error.code, dict) else {'error': error.code}
            response = JsonResponse(body, status=error.status)
            if error.status == 429:
                response['Retry-After'] = str(WINDOW)
        except Exception as error:
            # The type only: messages of database errors can contain a visitor's phone number.
            logger.error('Inbound lead failed: %s', type(error).__name__)
            response = JsonResponse({'error': 'try_again'}, status=503)
        return with_cors(request, response)

    def options(self, request, *args, **kwargs):
        return HttpResponse(status=204)

    def post(self, request):
        if too_many(request.headers.get('X-CRM-Key', '')[:40], client_ip(request) or ''):
            raise inbound.Refused(429, 'too_many_requests')
        length = request.headers.get('Content-Length', '')
        if length.isdigit() and int(length) > inbound.MAX_BODY:
            raise inbound.Refused(413, 'too_large')
        body = request.read(inbound.MAX_BODY + 1)
        if len(body) > inbound.MAX_BODY:
            raise inbound.Refused(413, 'too_large')
        if request.content_type != 'application/json':
            raise inbound.Refused(415, 'json_only')
        key, nonce = inbound.authenticate(request.headers, body)
        repeat_key = request.headers.get('Idempotency-Key', '')
        if len(repeat_key) > 100:
            raise inbound.Refused(400, 'invalid_idempotency_key')
        lead, created = inbound.receive(key, nonce, repeat_key, body)
        # The reference says nothing about the CRM: no id, no owner, no hint whether the person is known.
        return HttpResponse(json.dumps({'status': 'received'}), content_type='application/json', status=201 if created else 200)


class InboundHealth(View):
    http_method_names = ['get', 'head']

    def get(self, request):
        from .models import InboundKey
        InboundKey.objects.exists()
        return JsonResponse({'status': 'ok'}, headers={'Cache-Control': 'no-store'})
