"""Many people at the same moment. Real threads on real row locks, so these need PostgreSQL."""
import json
import secrets
import threading
import time
import unittest
from collections import Counter
from datetime import timedelta

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, connections
from django.test import Client, TransactionTestCase
from django.utils import timezone

from apps.crm.models import Account, Contact, InboundKey, InboundRequest, Lead, NumberSequence, Opportunity, Quotation, UnitMember
from apps.crm.services import inbound, leads, pipeline, quotations
from apps.crm.services.numbers import next_number
from apps.projects.models import Project, ProjectType

from .base import CRMTestCase

URL = '/api/crm/inbound/leads/'


@unittest.skipUnless(connection.vendor == 'postgresql', 'SQLite has no row locks: it lets one writer in at a time')
class ParallelTests(TransactionTestCase):
    person = CRMTestCase.__dict__['person']
    line = CRMTestCase.__dict__['line']
    account, deal, member = CRMTestCase.account, CRMTestCase.deal, CRMTestCase.member

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        CRMTestCase.__dict__['setUpTestData'].__func__(cls)

    def setUp(self):
        cache.clear()
        for model in (InboundRequest, InboundKey, Quotation, Opportunity, Lead, Contact, Account, Project, ProjectType, UnitMember, NumberSequence):
            model._base_manager.all().delete()

    def _fixture_teardown(self):
        """The company and its people stay for the next test; tearDownClass empties the database."""

    @classmethod
    def tearDownClass(cls):
        call_command('flush', verbosity=0, interactive=False)
        super().tearDownClass()

    def together(self, *jobs):
        """Start all jobs at once. Returns what each returned, or the exception it raised."""
        results, start = [None] * len(jobs), threading.Barrier(len(jobs))

        def run(index, job):
            try:
                start.wait(30)
                results[index] = job()
            except Exception as error:
                results[index] = error
            finally:
                connections.close_all()
        threads = [threading.Thread(target=run, args=item) for item in enumerate(jobs)]
        [thread.start() for thread in threads]
        [thread.join(60) for thread in threads]
        self.assertFalse(any(thread.is_alive() for thread in threads), 'a request hangs')
        return results

    def test_fifty_numbers_at_once_are_unique_and_without_gaps(self):
        numbers = self.together(*[lambda: next_number(self.tenant, 'HV')] * 50)
        self.assertEqual(sorted(int(str(number)[-4:]) for number in numbers), list(range(1, 51)))

    def test_fifty_quotations_at_once(self):
        account = self.account()
        quotes = self.together(*[lambda: quotations.create(self.tenant, unit=self.hvac, account=account, actor=self.boss, subject='Q',
                                                           lines=[self.line()]).number] * 50)
        self.assertEqual(len({str(number) for number in quotes}), 50)
        self.assertEqual(Quotation.objects.values('number').distinct().count(), 50)

    def post_lead(self, key, secret, phone, repeat=None):
        body, stamp, nonce = json.dumps({'name': 'Karim', 'phone': phone}).encode(), str(int(time.time())), secrets.token_hex(16)
        headers = {'X-CRM-Key': key.key_id, 'X-CRM-Timestamp': stamp, 'X-CRM-Nonce': nonce,
                   'X-CRM-Signature': inbound.signature(secret, stamp, nonce, body), 'Idempotency-Key': secrets.token_hex(8) if repeat is None else repeat}
        return Client().post(URL, body, content_type='application/json', headers=headers).status_code

    def test_inbound_leads_at_once_are_shared_out_without_deadlock(self):
        self.member(self.display, self.seller)
        self.member(self.display, self.colleague)
        key, secret = inbound.create_key(self.tenant, name='Site', unit=self.display, source=self.website)
        statuses = self.together(*[lambda number=number: self.post_lead(key, secret, f'017110001{number:02d}') for number in range(16)])
        self.assertEqual(statuses, [201] * 16)
        self.assertEqual(Counter(Lead.objects.values_list('owner_id', flat=True)), {self.seller.pk: 8, self.colleague.pk: 8})

    def test_submissions_with_and_without_a_repeat_key_do_not_block_each_other(self):
        key, secret = inbound.create_key(self.tenant, name='Site', unit=self.display, source=self.website)
        statuses = self.together(*[lambda number=number: self.post_lead(key, secret, f'017110002{number:02d}', '' if number % 2 else None)
                                   for number in range(16)])
        self.assertEqual(statuses, [201] * 16)

    def test_the_same_person_at_once_is_one_lead(self):
        key, secret = inbound.create_key(self.tenant, name='Site', unit=self.display, source=self.website)
        statuses = self.together(*[lambda: self.post_lead(key, secret, '01711000001')] * 8)
        self.assertEqual(sorted(statuses), [200] * 7 + [201])
        self.assertEqual(Lead.objects.get().repeat_count, 7)

    def test_the_same_submission_at_once_counts_once(self):
        key, secret = inbound.create_key(self.tenant, name='Site', unit=self.display, source=self.website)
        statuses = self.together(*[lambda: self.post_lead(key, secret, '01711000001', 'form-1')] * 8)
        self.assertEqual(sorted(statuses), [200] * 7 + [201])
        self.assertEqual((Lead.objects.get().repeat_count, InboundRequest.objects.exclude(idempotency_key='').count()), (0, 1))

    def test_double_click_on_convert_makes_one_deal(self):
        lead = Lead.objects.create(tenant=self.tenant, unit=self.hvac, name='Rahim', phone='+8801722222222', owner=self.seller)
        deals = self.together(*[lambda: leads.convert(Lead.objects.get(pk=lead.pk), actor=self.boss).pk] * 5)
        self.assertEqual(deals, [deals[0]] * 5)
        self.assertEqual([model.objects.count() for model in (Opportunity, Account, Contact)], [1, 1, 1])

    def test_double_click_on_won_and_on_create_project(self):
        deal = self.deal(amount=100, owner=self.seller)
        type(deal.unit).objects.filter(pk=deal.unit_id).update(won_needs_quote=False)
        won = deal.unit.stages.get(is_won=True)
        won.required_fields = []
        won.save()
        moved = self.together(*[lambda: pipeline.move(Opportunity.objects.get(pk=deal.pk), won, actor=self.boss).stage_id] * 5)
        self.assertEqual(moved, [won.pk] * 5)
        self.assertEqual(deal.activities.filter(summary__contains=f'\u2192 {won.name}').count(), 1)
        kind = ProjectType.objects.create(name='Install')
        projects = self.together(*[lambda: pipeline.create_project(deal, actor=self.boss, project_type=kind, start_date=timezone.localdate()).pk] * 5)
        self.assertEqual((projects, Project.objects.count()), ([projects[0]] * 5, 1))

    def test_a_quotation_is_decided_once(self):
        quote = quotations.create(self.tenant, unit=self.hvac, account=self.account(), actor=self.seller.user, owner=self.seller, subject='Q',
                                  lines=[self.line(1, 1000, discount=40)])
        self.assertEqual(quotations.submit(quote, actor=self.seller.user).status, Quotation.PENDING)
        results = self.together(*[lambda approve=approve: quotations.decide(quote, actor=self.boss, approve=approve, note='x').status
                                  for approve in (True, True, False, False)])
        self.assertEqual(sum(isinstance(result, ValidationError) for result in results), 3, results)
        self.assertEqual(Quotation.objects.get(pk=quote.pk).status, next(result for result in results if isinstance(result, str)))

    def test_a_new_member_takes_turns(self):
        now = timezone.now()
        old, new = self.member(self.hvac, self.seller), self.member(self.hvac, self.colleague)
        UnitMember.objects.filter(pk=old.pk).update(last_assigned_at=now - timedelta(minutes=1))
        lead, _ = leads.capture(self.tenant, self.hvac, name='A', phone='01711000009')
        self.assertEqual(lead.owner_id, new.employee_id)
