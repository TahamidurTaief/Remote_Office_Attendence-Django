"""Long imports and exports: in parts, resumable, and with memory that does not grow."""
import csv
import io
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.http import StreamingHttpResponse
from django.test.utils import CaptureQueriesContext

from apps.audit.models import AuditEvent
from apps.crm.models import Account, Contact, Lead, Product
from apps.crm.services import importing

from .base import CRMTestCase


class LongTableTests(CRMTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.boss)

    def upload(self, count, extra=''):
        rows = ''.join(f'Person {i},0171100{i:04d},p{i}@example.com\n' for i in range(count))
        answer = self.client.post('/crm/import/leads/', {'file': SimpleUploadedFile('long.csv', f'Name,Phone,Email\n{rows}{extra}'.encode())})
        self.assertEqual(answer.status_code, 302, answer.content[:300])
        return answer['Location'], {'map-name': 0, 'map-phone': 1, 'map-email': 2, 'unit': self.display.pk, 'policy': 'skip'}

    def test_import_goes_on_where_it_stopped_and_takes_no_row_twice(self):
        url, form = self.upload(120, 'Nobody,,\n')
        with patch.object(importing, 'SECONDS', 0):
            first = self.client.post(url, {**form, 'action': 'import'})
            self.assertContains(first, '<strong>50</strong> of 121 rows')
            self.assertEqual(Lead.objects.count(), 50)
            self.assertContains(self.client.get(url), 'This import was interrupted')
            again = self.client.post(url, {**form, 'action': 'import'})  # pressed twice: goes on, does not start over
            self.assertContains(again, '<strong>100</strong> of 121 rows')
            done = self.client.post(url, {'action': 'continue'}, follow=True)
        self.assertContains(done, 'A phone number or an email address is needed.')
        self.assertContains(done, '120 added, 0 updated, 0 skipped.')
        self.assertEqual(Lead.objects.count(), 120)
        self.assertEqual(AuditEvent.objects.filter(action='imported').count(), 1)
        self.assertEqual(self.client.post(url, {'action': 'continue'}).status_code, 302)
        self.assertEqual(Lead.objects.count(), 120)

    def test_check_needs_few_queries_and_agrees_with_the_import(self):
        Lead.objects.create(
            tenant=self.tenant, unit=self.display, source=self.website, name='Known', phone='+8801711000003')
        url, form = self.upload(80, 'Twin,01711000005,\nWrong,12,\n')
        with CaptureQueriesContext(connection) as asked:
            checked = self.client.post(url, {**form, 'action': 'check'})
        self.assertLessEqual(len(asked), 40)
        self.assertContains(checked, '<strong>79</strong> new, <strong>0</strong> updated, <strong>2</strong> skipped, <strong>1</strong> with problems')
        self.client.post(url, {**form, 'action': 'import'})
        self.assertEqual(Lead.objects.count(), 80)

    def test_check_finds_every_kind_whatever_the_letters_are(self):
        Account.objects.create(tenant=self.tenant, name='Rahim Traders')
        Contact.objects.create(tenant=self.tenant, name='Rahim', email='Rahim@Example.com')
        Product.objects.create(tenant=self.tenant, unit=self.display, sku='LED-18', name='Tube', is_trashed=True)
        for kind, row, mapping, result in (
            ('accounts', ['RAHIM traders'], {'name': 0}, (0, 1, 0)),
            ('contacts', ['Rahim', 'rahim@example.com'], {'name': 0, 'email': 1}, (0, 1, 0)),
            ('products', ['led-18', 'Tube'], {'sku': 0, 'name': 1}, (0, 0, 1)),
        ):
            for policy in ('skip', 'update'):
                importer = importing.Importer(kind, self.tenant, self.boss, None, unit=self.display, policy=policy)
                checked, saved = importer.check([row], mapping), importer.save_rows([row], mapping)
                self.assertEqual(checked, saved, (kind, policy))
            self.assertEqual((checked['created'], checked['updated'], len(checked['errors'])), result, kind)

    def test_csv_is_streamed_and_complete(self):
        Lead.objects.bulk_create(Lead(tenant=self.tenant, unit=self.display, source=self.website, name=f'Person {i}', phone=f'+88017110{i:05d}') for i in range(1203))
        answer = self.client.get('/crm/leads/?tab=all&export=csv')
        self.assertIsInstance(answer, StreamingHttpResponse)
        self.assertEqual(answer['Cache-Control'], 'private, no-store')
        table = list(csv.reader(io.StringIO(answer.getvalue().decode('utf-8-sig'))))
        self.assertEqual((len(table), len({row[0] for row in table})), (1204, 1204))

    def test_too_long_lists_say_so(self):
        Lead.objects.create(tenant=self.tenant, unit=self.display, source=self.website, name='A', phone='+8801711000001')
        with patch('apps.crm.views.leads.LeadList.export_limit', 0):
            self.assertContains(self.client.get('/crm/leads/?tab=all&export=xlsx', follow=True), 'choose CSV')
            self.assertEqual(self.client.get('/crm/leads/?tab=all&export=csv').status_code, 200)
