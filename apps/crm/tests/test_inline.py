"""One field changed in a list or on a card: right, scope, trail, refusal and the counters around it."""
import json
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.crm.models import FollowUp, Lead

from .test_pages import Records


class InlineTests(Records):
    def send(self, name, record, target, **data):
        return self.client.post(reverse(f'crm:{name}', args=[record.pk]), data, headers={'hx-request': 'true', 'hx-target': target})

    def lead(self, **data):
        return self.send('lead_set', self.records['lead'], f"lead-{self.records['lead'].pk}", **data)

    def deal(self, **data):
        return self.send('opportunity_set', self.records['opportunity'], f"deal-{self.records['opportunity'].pk}", **data)

    def said(self, response):
        return json.loads(response['HX-Trigger'])

    def test_status_of_a_lead(self):
        self.client.force_login(self.seller.user)
        lead, before = self.records['lead'], AuditEvent.objects.count()
        response = self.lead(status='contacted')
        self.assertTemplateUsed(response, 'crm/_row.html')
        self.assertTrue(response.content.decode().lstrip().startswith(f'<tr id="lead-{lead.pk}"'))
        self.assertNotContains(response, '<table')
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'contacted')
        self.assertIsNotNone(lead.responded_at)
        self.assertGreater(AuditEvent.objects.count(), before)
        self.assertEqual(AuditEvent.objects.latest('pk').actor_user, self.seller.user)
        self.assertEqual(lead.activities.first().summary, 'Contacted')
        events = self.said(response)
        self.assertIn('contacted', events['ft:toast']['message'])
        self.assertIn('ft:badges', events)
        self.assertNotIn('crm_leads', events['ft:badges'])  # nobody waits for a first call any more

    def test_a_lead_is_not_closed_or_converted_by_a_choice(self):
        self.client.force_login(self.seller.user)
        for status in ('lost', 'converted', 'nonsense', ''):
            response = self.lead(status=status)
            self.assertEqual((response.status_code, self.said(response)['ft:toast']['type']), (422, 'error'), status)
        lead = self.records['lead']
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'new')
        Lead.objects.filter(pk=lead.pk).update(status='lost')
        self.assertEqual(self.lead(status='new').status_code, 422)
        self.assertNotContains(self.client.get(reverse('crm:lead_list') + '?tab=closed'), f'id="lead-status-{lead.pk}"')

    def test_owner_of_a_lead(self):
        self.client.force_login(self.manager.user)
        self.assertContains(self.lead(owner=self.colleague.pk), self.colleague.get_full_name())
        lead = self.records['lead']
        lead.refresh_from_db()
        self.assertEqual(lead.owner, self.colleague)
        for stranger in (self.outsider.pk, 0, 'x', ''):  # outside the team of this manager, or nobody
            self.assertEqual(self.lead(owner=stranger).status_code, 422, stranger)
        lead.refresh_from_db()
        self.assertEqual(lead.owner, self.colleague)

    def test_who_may_not(self):
        for person, status in ((self.outsider, 404), (self.staff, 403), (self.engineer, None)):
            self.client.force_login(person.user)
            for response in (self.lead(status='contacted'), self.deal(owner=person.pk)):
                self.assertIn(response.status_code, (status,) if status else (403, 404), person)
        self.records['lead'].refresh_from_db()
        self.assertEqual(self.records['lead'].status, 'new')

    def test_owner_and_next_step_of_a_deal(self):
        self.client.force_login(self.manager.user)
        deal, day = self.records['opportunity'], timezone.localdate() + timedelta(days=5)
        response = self.deal(next=day.isoformat())
        self.assertContains(response, f'id="deal-{deal.pk}"')
        deal.refresh_from_db()
        self.assertEqual(timezone.localtime(deal.next_followup_at).date(), day)
        self.deal(next=(day + timedelta(days=1)).isoformat())  # moves the same follow-up
        self.assertEqual(deal.followups.filter(status=FollowUp.OPEN).count(), 1)
        self.assertContains(self.deal(owner=self.colleague.pk), self.colleague.get_full_name())
        self.assertEqual(deal.followups.get().assignee, self.colleague)
        for wrong in ('', 'tomorrow', '2026-02-31', (timezone.localdate() - timedelta(days=1)).isoformat()):
            self.assertEqual(self.deal(next=wrong).status_code, 422, wrong)

    def test_the_page_of_a_deal_is_drawn_again(self):
        self.client.force_login(self.seller.user)
        deal = self.records['opportunity']
        response = self.send('opportunity_set', deal, f'facts-{deal.pk}', next=timezone.localdate().isoformat())
        self.assertEqual(response.status_code, 204)
        self.assertIn('ft:refresh-list', self.said(response))

    def test_a_follow_up_is_ticked_off(self):
        self.client.force_login(self.seller.user)
        item = self.records['followup']
        response = self.client.post(reverse('crm:followup_action', args=[item.pk, 'done']), headers={'hx-request': 'true', 'hx-target': f'followup-{item.pk}'})
        self.assertContains(response, f'id="followup-{item.pk}"')
        self.assertEqual(self.said(response)['ft:toast']['message'], 'Call: done.')
        self.assertNotIn('crm_followups', self.said(response)['ft:badges'])
