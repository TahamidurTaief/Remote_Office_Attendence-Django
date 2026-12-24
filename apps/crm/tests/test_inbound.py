"""The public lead endpoint. Everything an attacker or a clumsy website may send."""
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.test import Client, LiveServerTestCase
from django.urls import reverse
from django.utils import timezone

from apps.crm.models import InboundKey, InboundRequest, Lead
from apps.crm.services import inbound
from fieldtrack.testing import LiveServerDatabaseMixin, wait_for_server_threads

from .base import CRMTestCase

URL = '/api/crm/inbound/leads/'
GOOD = {'name': 'Karim', 'phone': '01711-000001', 'message': 'Need a display', 'details': {'model': 'OH75A'}}


class InboundTests(CRMTestCase):
    def setUp(self):
        super().setUp()
        self.key, self.secret = inbound.create_key(self.tenant, name='Display', unit=self.display, source=self.website)
        self.browser = Client(enforce_csrf_checks=True)

    def send(self, data=GOOD, *, key=None, secret=None, stamp=None, nonce=None, body=None, content_type='application/json', **headers):
        body = body if body is not None else json.dumps(data).encode()
        stamp, nonce = str(stamp if stamp is not None else int(time.time())), nonce or secrets.token_hex(16)
        signed = {'X-CRM-Key': key or self.key.key_id, 'X-CRM-Timestamp': stamp, 'X-CRM-Nonce': nonce,
                  'X-CRM-Signature': inbound.signature(secret or self.secret, stamp, nonce, body), **headers}
        return self.browser.post(URL, body, content_type=content_type, headers=signed)

    def test_signed_lead_arrives_in_the_unit_of_the_key(self):
        self.member(self.display, self.seller)
        response = self.send({**GOOD, 'unit': 'hvac', 'owner': self.outsider.pk, 'status': 'lost', 'tenant': self.other_tenant.pk, 'utm': {'utm_campaign': 'Eid', 'x': 1}})
        self.assertEqual((response.status_code, response.json()), (201, {'status': 'received'}))
        lead = Lead.objects.get()
        self.assertEqual((lead.tenant, lead.unit, lead.source, lead.owner, lead.status), (self.tenant, self.display, self.website, self.seller, 'new'))
        self.assertEqual((lead.phone, lead.details, lead.utm), ('+8801711000001', {'model': 'OH75A'}, {'utm_campaign': 'Eid'}))

    def test_repeat_is_not_revealed(self):
        first, second = self.send(), self.send()
        self.assertEqual((first.status_code, second.status_code), (201, 200))
        self.assertEqual(first.json(), second.json())
        self.assertEqual((Lead.objects.count(), Lead.objects.get().repeat_count), (1, 1))

    def test_every_bad_signature_looks_the_same(self):
        other, other_secret = inbound.create_key(self.tenant, name='Old', unit=self.display, source=self.website)
        InboundKey.objects.filter(pk=other.pk).update(is_active=False)
        now = int(time.time())
        cases = [dict(key='crm_unknown'), dict(secret='wrong'), dict(stamp=now - 301), dict(stamp=now + 320), dict(stamp='soon'), dict(nonce='short'),
                 dict(nonce='x' * 81), dict(key=other.key_id, secret=other_secret), {'X-CRM-Signature': ''}, {'X-CRM-Signature': '\u00e9'}]
        for case in cases:
            with self.subTest(case):
                response = self.send(**case)
                self.assertEqual((response.status_code, response.json()), (401, {'error': 'unauthorized'}))
        self.assertEqual(self.browser.post(URL, GOOD, content_type='application/json').status_code, 401)
        self.assertFalse(Lead.objects.exists())

    def test_changed_body_is_refused(self):
        body = json.dumps(GOOD).encode()
        stamp, nonce = str(int(time.time())), secrets.token_hex(16)
        headers = {'X-CRM-Key': self.key.key_id, 'X-CRM-Timestamp': stamp, 'X-CRM-Nonce': nonce, 'X-CRM-Signature': inbound.signature(self.secret, stamp, nonce, body)}
        self.assertEqual(self.browser.post(URL, body.replace(b'Karim', b'Kazim'), content_type='application/json', headers=headers).status_code, 401)

    def test_replay_and_idempotency(self):
        nonce = secrets.token_hex(16)
        self.assertEqual([self.send(nonce=nonce).status_code for _ in range(2)], [201, 409])
        again = [self.send({**GOOD, 'phone': '01711000009'}, **{'Idempotency-Key': 'form-7'}).status_code for _ in range(2)]
        self.assertEqual(again, [201, 200])
        self.assertEqual(Lead.objects.get(phone='+8801711000009').repeat_count, 0)

    def test_a_refused_request_may_be_sent_again(self):
        nonce = secrets.token_hex(16)
        self.assertEqual(self.send({'name': ''}, nonce=nonce).status_code, 422)
        self.assertEqual(self.send(nonce=nonce).status_code, 201)

    def test_limits(self):
        self.assertEqual(self.send(body=b'{"name": "' + b'x' * 33000 + b'"}').status_code, 413)
        self.assertEqual(self.send(content_type='text/plain').status_code, 415)
        for body in (b'[]', b'{', b'"x"', b'[' * 20000):
            self.assertEqual(self.send(body=body).status_code, 400)
        self.assertEqual(self.browser.get(URL).status_code, 405)

    def test_rate_limit(self):
        statuses = [self.send({**GOOD, 'phone': f'0171100{number:04d}'}).status_code for number in range(21)]
        self.assertEqual((set(statuses[:20]), statuses[20]), ({201}, 429))

    def test_fields_are_checked_and_cleaned(self):
        response = self.send({'name': 'A', 'phone': 'abc', 'email': 'x', 'budget': 'lots'})
        self.assertEqual((response.status_code, response.json()['fields']), (422, {'phone': 'invalid', 'email': 'invalid', 'budget': 'invalid'}))
        self.assertEqual(self.send({'name': 'A'}).json()['fields'], {'phone': 'phone_or_email_required'})
        self.send({**GOOD, 'name': '<b>Karim</b><script>alert(1)</script>' + 'x' * 300, 'message': 'a\x00b' + 'y' * 9000, 'details': {'size_inch': 'big', 'other': 'x'}})
        lead = Lead.objects.get()
        self.assertNotIn('<', lead.name)
        self.assertEqual((len(lead.name), '\x00' in lead.requirement, lead.details), (150, False, {}))
        self.assertIn('Screen size (inch): big', lead.requirement)

    def test_robot_gets_the_normal_answer_and_no_lead(self):
        response = self.send({**GOOD, inbound.HONEYPOT: 'http://spam.test'})
        self.assertEqual((response.status_code, response.json()), (201, {'status': 'received'}))
        self.assertFalse(Lead.objects.exists())

    def test_cors_only_for_our_sites(self):
        ours = self.browser.options(URL, headers={'Origin': 'https://signtechemart.com'})
        self.assertEqual((ours.status_code, ours['Access-Control-Allow-Origin']), (204, 'https://signtechemart.com'))
        self.assertNotIn('Access-Control-Allow-Origin', self.browser.options(URL, headers={'Origin': 'https://evil.test'}))
        self.assertNotIn('Access-Control-Allow-Credentials', ours)

    def test_errors_and_logs_tell_nothing(self):
        with patch('apps.crm.services.leads.capture', side_effect=RuntimeError('01711000001')), self.assertLogs('apps.crm.api', 'ERROR') as logs:
            response = self.send()
        self.assertEqual((response.status_code, response.json()), (503, {'error': 'try_again'}))
        self.assertNotIn('01711000001', ' '.join(logs.output))

    def test_the_audit_log_names_the_lead_and_never_the_secret(self):
        from apps.audit.models import AuditEvent
        self.send()
        lead = Lead.objects.get()
        event = AuditEvent.objects.get(object_type='Lead', object_id=str(lead.pk), action='created')
        self.assertEqual(event.ip_address, '127.0.0.1')
        self.client.force_login(self.boss)
        self.client.post(reverse('settings:integrations'), {'action': 'rotate', 'key': self.key.pk})
        fresh = InboundKey.objects.get(pk=self.key.pk).secret
        for row in AuditEvent.objects.filter(module='crm').values():
            self.assertNotIn(self.secret, str(row))
            self.assertNotIn(fresh, str(row))

    def test_secret_is_stored_encrypted_shown_once_and_rotated(self):
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute(f'SELECT secret FROM {InboundKey._meta.db_table} WHERE id = %s', [self.key.pk])
            self.assertNotIn(self.secret, cursor.fetchone()[0])
        self.client.force_login(self.boss)
        page = reverse('settings:integrations')
        self.assertNotContains(self.client.get(page), self.secret)
        shown = self.client.post(page, {'action': 'rotate', 'key': self.key.pk}, follow=True)
        fresh = InboundKey.objects.get(pk=self.key.pk).secret
        self.assertContains(shown, fresh)
        self.assertNotContains(self.client.get(page), fresh)
        self.assertEqual((self.send().status_code, self.send(secret=fresh).status_code), (201, 200))
        InboundKey.objects.filter(pk=self.key.pk).update(previous_valid_until=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.send().status_code, 401)

    def test_settings_page_creates_tests_and_switches_off(self):
        self.client.force_login(self.boss)
        page = reverse('settings:integrations')
        response = self.client.post(page, {'action': 'create', 'name': 'Emart', 'unit': self.emart.pk, 'source': self.website.pk}, follow=True)
        key = InboundKey.objects.get(name='Emart')
        self.assertContains(response, key.secret)
        self.client.post(page, {'action': 'test', 'key': key.pk})
        self.assertEqual(Lead.objects.get().name, 'Test lead')
        self.client.post(page, {'action': 'toggle', 'key': key.pk})
        self.assertFalse(InboundKey.objects.get(pk=key.pk).is_active)
        self.client.force_login(self.manager.user)
        self.assertEqual(self.client.get(page).status_code, 403)
        self.assertEqual(self.client.post(page, {'action': 'rotate', 'key': key.pk}).status_code, 403)

    def test_health_and_cleanup(self):
        self.assertEqual(self.browser.get('/api/crm/inbound/health/').json(), {'status': 'ok'})
        self.send()
        InboundRequest.objects.update(created_at=timezone.now() - timedelta(days=8))
        self.assertEqual(inbound.forget_old_requests(self.tenant), 1)

    def test_csrf_still_protects_every_other_page(self):
        self.browser.force_login(self.boss)
        self.assertEqual(self.browser.post(reverse('crm:lead_add'), {}).status_code, 403)
        from fieldtrack import urls
        self.assertTrue(re.search('inbound', str(urls.urlpatterns)))


class DocumentedExampleTests(LiveServerDatabaseMixin, LiveServerTestCase):
    """The examples of docs/crm_inbound_api.md run exactly as printed. Only the server name is replaced."""
    TOOLS = {'bash': ('bash', 'openssl', 'curl'), 'js': ('node',), 'python': ()}

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        CRMTestCase.__dict__['setUpTestData'].__func__(type(self))
        self.key, secret = inbound.create_key(self.tenant, name='Docs', unit=self.display, source=self.website)
        self.environment = {**os.environ, 'CRM_KEY': self.key.key_id, 'CRM_SECRET': secret, 'NO_PROXY': '*'}
        text = Path(settings.BASE_DIR, 'docs/crm_inbound_api.md').read_text(encoding='utf-8')
        self.examples = {language: code.replace('https://trackme.signtechlimited.com', self.live_server_url)
                         for language, code in re.findall(r'```(\w+)\n(.*?)```', text, re.S)}

    person = CRMTestCase.__dict__['person']

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        wait_for_server_threads()

    def run_example(self, language, *command, before='', after=''):
        missing = [tool for tool in self.TOOLS[language] if not shutil.which(tool)]
        if missing:
            self.skipTest(f'{", ".join(missing)} is not installed')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, {'bash': 'a.sh', 'js': 'a.mjs', 'python': 'a.py'}[language])
            path.write_text(before + self.examples[language] + after, encoding='utf-8', newline='\n')
            done = subprocess.run([shutil.which(command[0]) or command[0], *command[1:], path.as_posix()], env=self.environment, capture_output=True, text=True,
                                  encoding='utf-8', timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_shell(self):
        self.assertIn('{"status": "received"}', self.run_example('bash', 'bash'))
        self.assertEqual(Lead.objects.get().details, {'model': 'OH75A'})

    def test_node(self):
        call = "\nconsole.log(await sendLead({ name: 'Rina \u09B0\u09BF\u09A8\u09BE', phone: '01711-000002' }, 'form-9'));\n"
        self.assertEqual(self.run_example('js', 'node', after=call).strip(), 'true')
        self.assertEqual(Lead.objects.get().name, 'Rina \u09b0\u09bf\u09a8\u09be')

    def test_python(self):
        call = "\n\nprint(send_lead({'name': 'Karim', 'phone': '01711-000003', 'message': 'x'}, 'form-3'))\n"
        self.assertEqual(self.run_example('python', sys.executable, after=call).strip(), 'True')
        self.assertEqual(Lead.objects.get().phone, '+8801711000003')
        self.environment['CRM_SECRET'] = 'wrong'
        self.assertEqual(self.run_example('python', sys.executable, after=call).strip(), 'False')
