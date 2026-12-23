"""Numbers under load, demo data, page budgets, and CRM records inside a backup."""
import tempfile
import threading
import time
import zipfile
from datetime import timedelta
from io import StringIO
from pathlib import Path

from django.apps import apps
from django.core.management import call_command
from django.db import OperationalError, connection, connections
from django.db.models import Sum
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import TrashEntry
from apps.backups import exporter, importer
from apps.crm.defaults import ensure_defaults
from apps.crm.models import Account, Lead, Opportunity, Product, Quotation
from apps.crm.services.numbers import next_number
from apps.tenants.models import Tenant

from .base import CRMTestCase


class NumberTests(TransactionTestCase):
    def test_parallel_requests_never_get_the_same_number(self):
        tenant = Tenant.objects.create(name='Parallel', slug='parallel')
        numbers, start = [], threading.Barrier(4)

        def work():
            start.wait()
            try:
                for _ in range(10):
                    for _ in range(400):
                        try:
                            numbers.append(next_number(tenant, 'HV'))
                            break
                        except OperationalError:  # SQLite answers "locked" where PostgreSQL waits
                            time.sleep(0.005)
            finally:
                connections.close_all()
        threads = [threading.Thread(target=work) for _ in range(4)]
        [thread.start() for thread in threads]
        [thread.join() for thread in threads]
        self.assertEqual(sorted(int(number[-4:]) for number in numbers), list(range(1, 41)))


class DemoAndBudgetTests(CRMTestCase):
    BUDGET, SIZE = 25, 120 * 1024
    PAGES = ('overview', 'lead_list', 'pipeline', 'account_list', 'contact_list', 'quotation_list', 'service', 'contract_list', 'ticket_list',
             'followups', 'activities', 'product_list', 'reports')

    def test_demo_data_pages_stay_inside_their_budget_and_clear_removes_all(self):
        call_command('seed_crm_demo', leads=60, stdout=StringIO())
        self.client.force_login(self.boss)
        urls = [reverse(f'crm:{name}') for name in self.PAGES] + [Lead.objects.first().get_absolute_url(), Quotation.objects.first().get_absolute_url(), Account.objects.first().get_absolute_url()]
        for url in urls:
            self.client.get(url)
            with self.subTest(url), CaptureQueriesContext(connection, ) as queries:
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertLessEqual(len(queries), self.BUDGET if url.count('/') < 4 else 40, '\n'.join(query['sql'][:160] for query in queries))
                self.assertLess(len(response.content), self.SIZE)
        call_command('seed_crm_demo', clear=True, stdout=StringIO())
        self.assertEqual([model.objects.count() for model in (Lead, Account, Opportunity, Quotation, Product)], [0] * 5)


class BackupTests(CRMTestCase):
    """CRM data goes out in the portable archive and comes back with its links and amounts."""

    @staticmethod
    def models():
        return [model for model in apps.get_app_config('crm').get_models() if model.__name__ not in ('InboundKey', 'InboundRequest')]

    def snapshot(self):
        quotes = {quote.number: (quote.grand_total, quote.lines.count(), quote.account.name if quote.account else '', quote.opportunity_id is not None)
                  for quote in Quotation.objects.select_related('account')}
        return ({model.__name__: model.objects.count() for model in self.models()}, quotes,
                Opportunity.objects.aggregate(total=Sum('amount')), sorted(Lead.objects.values_list('phone', 'owner__employee_number', 'status', 'unit__code')))

    def wipe(self):
        with connection.constraint_checks_disabled():
            for model in self.models():
                model.objects.all()._raw_delete(model.objects.db)
        connection.check_constraints()

    def test_round_trip_into_an_empty_crm_and_into_a_fresh_one_with_defaults(self):
        call_command('seed_crm_demo', leads=12, stdout=StringIO())
        # The importer refuses archives with records that have no stable id (notifications, logs, approval runs), whatever the module.
        Quotation.objects.update(workflow=None)
        for label in importer.UNSUPPORTED_IDENTITY_MODELS:
            apps.get_model(label).objects.all().delete()
        before = self.snapshot()
        self.assertTrue(before[1])
        with tempfile.TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder):
            path = str(Path(folder, 'crm.zip'))
            exporter.export_portable_archive(path)
            sha = importer.compute_file_sha256(path)
            for defaults in (False, True):
                with self.subTest(defaults_exist=defaults):
                    self.wipe()
                    if defaults:
                        ensure_defaults(self.tenant)
                        ensure_defaults(self.other_tenant)
                    importer.execute_additive_import(path, expected_sha256=sha)
                    self.assertEqual(self.snapshot(), before)
            self.assertEqual(importer.execute_additive_import(path, expected_sha256=sha)['created_total'], 0)

    def test_every_module_of_the_project_is_backed_up_or_excluded_by_name(self):
        ours = {config.label for config in apps.get_app_configs() if config.name.startswith('apps.') and list(config.get_models())}
        self.assertEqual(ours - set(exporter.BUSINESS_APP_LABELS), set())

    def test_website_keys_stay_out_of_the_archive(self):
        from apps.crm.services import inbound
        _, secret = inbound.create_key(self.tenant, name='Display site', unit=self.display, source=self.website)
        with tempfile.TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder):
            path = Path(folder, 'crm.zip')
            exporter.export_portable_archive(str(path))
            with zipfile.ZipFile(path) as archive:
                contents = {name: archive.read(name) for name in archive.namelist()}
        self.assertEqual([name for name, content in contents.items() if secret.encode() in content], [])
        self.assertEqual([name for name in contents if 'inboundkey' in name.lower()], [])


class UndoTests(CRMTestCase):
    def delete(self, person, record):
        self.client.force_login(person)
        return self.client.post(reverse('crm:account_delete', args=[record.pk]), follow=True)

    def test_undo_is_offered_once_and_brings_the_record_back(self):
        account = self.account('Padma Textiles', owner=self.manager)
        page = self.delete(self.manager.user, account)
        entry = TrashEntry.objects.get(object_id=str(account.pk), module='crm')
        url = reverse('crm:undo_delete', args=[entry.pk])
        self.assertContains(page, url)
        self.assertNotContains(self.client.get(reverse('crm:account_list')), url)
        self.assertRedirects(self.client.post(url), account.get_absolute_url())
        account.refresh_from_db()
        self.assertFalse(account.is_trashed)

    def test_only_the_same_person_and_only_for_a_short_time(self):
        account = self.account('Padma Textiles', owner=self.manager)
        self.delete(self.manager.user, account)
        entry = TrashEntry.objects.get(object_id=str(account.pk), module='crm')
        url = reverse('crm:undo_delete', args=[entry.pk])
        self.client.force_login(self.boss)
        self.client.post(url)
        TrashEntry.objects.filter(pk=entry.pk).update(deleted_at=timezone.now() - timedelta(minutes=11))
        self.client.force_login(self.manager.user)
        self.client.post(url)
        account.refresh_from_db()
        self.assertTrue(account.is_trashed)
