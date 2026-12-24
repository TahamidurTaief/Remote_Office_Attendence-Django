"""Leads sent by the company websites. See docs/crm_inbound_api.md for the format."""
import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.html import strip_tags

from ..models import InboundKey, InboundRequest
from ..phones import normalize_phone
from . import leads

MAX_BODY = 32 * 1024
MAX_SKEW = 300
OLD_SECRET_VALID = timedelta(hours=24)
KEEP_REQUESTS = timedelta(days=7)
NONCE = re.compile(r'[A-Za-z0-9_-]{16,80}')
TEXT = {'name': 150, 'company': 200, 'phone': 30, 'email': 254, 'city': 80, 'address': 300, 'message': 5000}
UTM = ('utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content', 'page', 'referrer')
HONEYPOT = 'website_url'


class Refused(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


def new_secret():
    return secrets.token_urlsafe(32)


def create_key(tenant, *, name, unit, source):
    secret = new_secret()
    key = InboundKey.objects.create(tenant=tenant, name=name, unit=unit, source=source, key_id=f'crm_{secrets.token_hex(8)}', secret=secret)
    return key, secret


def rotate(key):
    """New secret at once; the old one keeps working for a day, so the website can be updated without losing leads."""
    secret = new_secret()
    key.previous_secret, key.previous_valid_until, key.secret = key.secret, timezone.now() + OLD_SECRET_VALID, secret
    key.save()
    return secret


def signature(secret, timestamp, nonce, body):
    return hmac.new(secret.encode(), f'{timestamp}.{nonce}.'.encode() + body, hashlib.sha256).hexdigest()


def authenticate(headers, body):
    """The key of a correctly signed, fresh request. Every failure looks the same to the sender."""
    key = InboundKey.objects.select_related('unit', 'source', 'tenant').filter(key_id=headers.get('X-CRM-Key', '')[:40], is_active=True).first()
    stamp, nonce, given = headers.get('X-CRM-Timestamp', ''), headers.get('X-CRM-Nonce', ''), headers.get('X-CRM-Signature', '')
    valid_secrets = [key.secret] if key else [new_secret()]  # same amount of work for unknown keys
    if key and key.previous_secret and key.previous_valid_until and key.previous_valid_until > timezone.now():
        valid_secrets.append(key.previous_secret)
    matches = [hmac.compare_digest(signature(secret, stamp, nonce, body).encode(), given.encode()) for secret in valid_secrets]
    fresh = stamp.isascii() and stamp.isdigit() and len(stamp) <= 12 and abs(time.time() - int(stamp)) <= MAX_SKEW
    if key is None or not any(matches) or not fresh or not NONCE.fullmatch(nonce) or key.tenant.status != 'active' or not key.unit.is_active:
        raise Refused(401, 'unauthorized')
    return key, nonce


def _plain(value, limit):
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ''
    text = re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', '', strip_tags(str(value))).strip()
    return text[:limit]


def clean(key, body):
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise Refused(400, 'invalid_json')
    if not isinstance(data, dict):
        raise Refused(400, 'invalid_json')
    values = {name: _plain(data.get(name, ''), limit) for name, limit in TEXT.items()}
    errors = {}
    if not values['name']:
        errors['name'] = 'required'
    if values['phone']:
        values['phone'] = normalize_phone(values['phone'])
        if not values['phone']:
            errors['phone'] = 'invalid'
    if values['email']:
        try:
            validate_email(values['email'])
        except ValidationError:
            errors['email'] = 'invalid'
    if not errors and not values['phone'] and not values['email']:
        errors['phone'] = 'phone_or_email_required'
    budget = _plain(data.get('budget', ''), 20)
    if budget:
        try:
            budget = Decimal(budget.replace(',', '')).quantize(Decimal('0.01'))
            if not 0 <= budget < Decimal('1e12'):
                raise InvalidOperation
        except InvalidOperation:
            errors['budget'] = 'invalid'
    if errors:
        raise Refused(422, errors)
    raw = data.get('details') if isinstance(data.get('details'), dict) else {}
    details, extra = {}, []
    for question in key.unit.lead_fields:
        text = _plain(raw.get(question['key'], ''), 300)
        if not text:
            continue
        try:  # a website may lag behind the settings; its answer is kept as text instead of losing the lead
            details.update(leads.clean_details(key.unit, {question['key']: text}))
        except ValidationError:
            extra.append(f"{question['label']}: {text}")
    message = '\n'.join(filter(None, [values.pop('message'), *extra]))
    utm = data.get('utm') if isinstance(data.get('utm'), dict) else {}
    return {**values, 'requirement': message, 'budget': budget or None, 'details': details, 'consent': data.get('consent') is True,
            'has_whatsapp': data.get('has_whatsapp') is True,
            'utm': {name: text for name in UTM if (text := _plain(utm.get(name, ''), 300))}}, bool(_plain(data.get(HONEYPOT, ''), 10))


@transaction.atomic
def receive(key, nonce, idempotency_key, body):
    """-> (lead or None, created). None: a robot filled the hidden field and gets the normal answer."""
    try:
        with transaction.atomic():
            entry = InboundRequest.objects.create(tenant=key.tenant, key=key, nonce=nonce, idempotency_key='')
    except IntegrityError:
        raise Refused(409, 'replayed')
    # Every request locks the key first and the business unit second (in leads.capture). With a different order for some of
    # them, two requests wait for each other. It also makes the same submission arriving twice at once wait for the first.
    InboundKey.objects.select_for_update(of=('self',)).get(pk=key.pk)
    if idempotency_key:
        earlier = InboundRequest.objects.filter(key=key, idempotency_key=idempotency_key).select_related('lead').first()
        if earlier:
            return earlier.lead, False
    data, robot = clean(key, body)
    lead, created = (None, True) if robot else leads.capture(key.tenant, key.unit, source=key.source, **data)
    entry.lead, entry.idempotency_key = lead, idempotency_key
    entry.save()
    InboundKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now(), accepted_count=F('accepted_count') + (0 if robot else 1))
    return lead, created


def send_test(key):
    """Runs a signed request through the same code as a real one."""
    body = json.dumps({'name': 'Test lead', 'phone': '01700000000', 'message': f'Sent from Settings to check "{key.name}".'}).encode()
    stamp, nonce = str(int(time.time())), secrets.token_hex(16)
    headers = {'X-CRM-Key': key.key_id, 'X-CRM-Timestamp': stamp, 'X-CRM-Nonce': nonce, 'X-CRM-Signature': signature(key.secret, stamp, nonce, body)}
    if not key.is_active:
        lead, created = leads.capture(key.tenant, key.unit, source=key.source, name='Test lead', phone='01700000000', requirement='Test')
        return lead, created
    checked, nonce = authenticate(headers, body)
    return receive(checked, nonce, '', body)


def forget_old_requests(tenant):
    return InboundRequest.objects.filter(tenant=tenant, created_at__lt=timezone.now() - KEEP_REQUESTS).delete()[0]
