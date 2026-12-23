"""Scheduled jobs, search, assistant, badges and dashboards."""
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.nav_badges import get_badges
from apps.accounts.search_service import GlobalSearchService
from apps.admin_panel.ai_service import OperationalContextService
from apps.crm.models import Lead
from apps.crm.services import activities, jobs, quotations
from apps.crm.services.today import summary
from apps.notifications.models import Notification
from apps.tenants.models import JobRun, TenantMembership

from .base import CRMTestCase

NAMES = ('crm_assign_unassigned', 'crm_sla_check', 'crm_followup_digest', 'crm_expire_quotations', 'crm_amc_renewals', 'crm_stale_leads')


class MaskTests(SimpleTestCase):
    def test_contacts_go_and_numbers_stay(self):
        text = 'Call +8801712345678 or 01712-345678, a.b@example.test. 2026-12-23 10:15, 12450000.00 BDT, HV-2026-0001, +44 20 7946 0958'
        self.assertEqual(jobs.mask_contacts(text), 'Call [phone] or [phone], [email]. 2026-12-23 10:15, 12450000.00 BDT, HV-2026-0001, [phone]')


class JobTests(CRMTestCase):
    def lead(self, tenant=None, unit=None, **data):
        return Lead.objects.create(**{'tenant': tenant or self.tenant, 'unit': unit or self.hvac, 'name': 'Rahim', 'phone': '+8801722222222', **data})

    def told(self, person, kind=None):
        rows = Notification.objects.filter(recipient=getattr(person, 'user', person), notif_type__startswith='crm')
        return rows.filter(notif_type=kind) if kind else rows

    def run_job(self, work, *args):
        with self.captureOnCommitCallbacks(execute=True):
            return work(self.tenant, *args)

    def test_every_command_runs_and_is_recorded(self):
        for name in NAMES:
            call_command(name, stdout=StringIO())
            run = JobRun.objects.filter(tenant=self.tenant, name=name).get()
            self.assertTrue(run.ok and run.finished_at)

    def test_a_failure_is_recorded_and_does_not_stop_other_companies(self):
        def work(tenant):
            if tenant == self.tenant:
                raise RuntimeError('secret 01712345678')
            return {'stale': 0}
        with patch('apps.crm.management.commands.crm_stale_leads.Command.work', staticmethod(work)), self.assertRaises(CommandError), \
                self.assertLogs('apps.crm.management.commands._job', 'ERROR'):
            call_command('crm_stale_leads', stdout=StringIO())
        self.assertEqual((JobRun.objects.get(tenant=self.tenant).ok, JobRun.objects.get(tenant=self.tenant).error), (False, 'RuntimeError'))
        self.assertTrue(JobRun.objects.get(tenant=self.other_tenant).ok)

    def test_waiting_leads_are_assigned_when_somebody_is_there(self):
        lead = self.lead()
        self.assertEqual(self.run_job(jobs.assign_unassigned), {'assigned': 0, 'still_waiting': 1})
        self.member(self.hvac, self.seller)
        self.assertEqual(self.run_job(jobs.assign_unassigned), {'assigned': 1, 'still_waiting': 0})
        self.assertEqual(Lead.objects.get(pk=lead.pk).owner, self.seller)
        self.assertEqual(self.run_job(jobs.assign_unassigned), {'assigned': 0, 'still_waiting': 0})

    def test_late_response_is_told_once_to_owner_and_manager(self):
        self.lead(owner=self.seller, response_due_at=timezone.now() - timedelta(minutes=1))
        self.lead(owner=self.seller, response_due_at=timezone.now() - timedelta(minutes=1), is_trashed=True)
        self.lead(owner=self.seller, response_due_at=timezone.now() - timedelta(minutes=1), responded_at=timezone.now())
        self.assertEqual([self.run_job(jobs.sla_check)['alerted'] for _ in range(2)], [1, 0])
        self.assertEqual((self.told(self.seller).count(), self.told(self.manager).count()), (1, 1))
        response = self.client.get(self.told(self.seller).get().target_url)
        self.assertEqual(response.status_code, 302)  # to the login, not a dead link

    def test_managers_of_another_company_hear_nothing(self):
        TenantMembership.objects.filter(user=self.manager.user).update(tenant=self.other_tenant)
        self.lead(response_due_at=timezone.now() - timedelta(minutes=1))
        self.run_job(jobs.sla_check)
        self.assertFalse(self.told(self.manager).exists())

    def test_reminder_and_morning_summary_come_once(self):
        morning = timezone.make_aware(datetime.combine(timezone.localdate(), datetime.min.time())).replace(hour=9, minute=5)
        lead = self.lead(owner=self.seller)
        activities.plan(lead, 'Call', morning + timedelta(minutes=10), assignee=self.seller)
        activities.plan(lead, 'Visit', morning + timedelta(hours=5), assignee=self.seller)
        activities.plan(lead, 'Old', morning - timedelta(days=1), assignee=self.seller)
        self.assertEqual(self.run_job(jobs.followup_digest, morning - timedelta(minutes=30)), {'reminded': 0, 'digests': 0})
        with patch('django.utils.timezone.now', return_value=morning):
            self.assertEqual(self.run_job(jobs.followup_digest, morning), {'reminded': 1, 'digests': 1})
            self.assertEqual(self.run_job(jobs.followup_digest, morning), {'reminded': 0, 'digests': 0})
        note = self.told(self.seller, 'crm_digest').get()
        self.assertEqual(note.title, '3 follow-up(s) today, 1 late')
        self.assertIn('Call: Rahim', note.message)

    def test_work_on_a_trashed_lead_is_silent(self):
        lead = self.lead(owner=self.seller)
        activities.plan(lead, 'Call', timezone.now() + timedelta(minutes=5), assignee=self.seller)
        Lead.objects.filter(pk=lead.pk).update(is_trashed=True)
        self.assertEqual(self.run_job(jobs.followup_digest)['reminded'], 0)

    def test_stale_leads_once_until_there_is_new_activity(self):
        old = timezone.now() - timedelta(days=30)
        lead = self.lead(owner=self.seller, last_activity_at=old)
        self.lead(owner=self.seller, last_activity_at=old, next_followup_at=timezone.now() + timedelta(days=1))
        self.assertEqual([self.run_job(jobs.stale_leads)['stale'] for _ in range(2)], [1, 0])
        activities.log(lead, 'note', 'Talked', actor=self.seller.user)
        lead.refresh_from_db()
        self.assertIsNone(lead.stale_alert_at)

    def test_quotation_warning_then_expiry(self):
        quote = quotations.create(self.tenant, unit=self.hvac, account=self.account(owner=self.seller), actor=self.seller.user, owner=self.seller,
                                  subject='AC', lines=[self.line(1, 100)], valid_until=timezone.localdate() + timedelta(days=2))
        quotations.submit(quote, actor=self.seller.user)
        quotations.mark_sent(quote, actor=self.seller.user)
        self.assertEqual([self.run_job(jobs.expire_quotations) for _ in range(2)], [{'expired': 0, 'warned': 1}, {'expired': 0, 'warned': 0}])


class IntegrationTests(CRMTestCase):
    def setUp(self):
        super().setUp()
        self.account_ = self.account(owner=self.seller)
        self.lead = Lead.objects.create(tenant=self.tenant, unit=self.hvac, name='Rahim Uddin', phone='+8801722222222', owner=self.seller)
        activities.plan(self.lead, 'Call 01722222222', timezone.now(), assignee=self.seller)

    def test_search_finds_a_phone_number_in_any_spelling(self):
        for text in ('+8801722222222', '01722-222222', '8801722222222', 'rahim'):
            with self.subTest(text):
                self.assertIn(self.lead.get_absolute_url(), [item['href'] for item in GlobalSearchService.search(self.seller.user, text)])
                for person in (self.outsider, self.staff):
                    self.assertNotIn(self.lead.get_absolute_url(), [item['href'] for item in GlobalSearchService.search(person.user, text)])
        self.assertIn(self.account_.get_absolute_url(), [item['href'] for item in GlobalSearchService.search(self.boss, 'lalon')])

    def test_assistant_sees_numbers_but_no_phone_numbers(self):
        data = OperationalContextService.get_scoped_context(self.seller.user, 'staff')
        self.assertEqual(data['crm']['followups_due_today_or_late'], 1)
        self.assertEqual((data['crm']['next_followups'][0]['phone'], data['crm']['next_followups'][0]['what']), ('[phone]', 'Call [phone]'))
        self.assertNotIn('crm', OperationalContextService.get_scoped_context(self.staff.user, 'staff'))
        with patch('apps.tenants.app_settings.get_setting', return_value=False):
            open_data = OperationalContextService.get_scoped_context(self.seller.user, 'staff')
        self.assertEqual(open_data['crm']['next_followups'][0]['phone'], '+8801722222222')

    def test_badges_and_dashboards(self):
        badges = get_badges(self.seller.user, 'staff')
        self.assertEqual((badges['crm_leads'], badges['crm_followups']), (1, 1))
        self.assertEqual(get_badges(self.staff.user, 'staff')['crm_leads'], 0)
        self.assertIsNone(summary(self.staff.user, self.tenant))
        self.client.force_login(self.boss)
        self.assertContains(self.client.get(reverse('dashboard')), 'Follow-ups due today')
        self.client.force_login(self.seller.user)
        page = self.client.get(reverse('staff:home'))
        self.assertContains(page, 'Follow-ups due today')
        self.assertContains(page, reverse('crm:pipeline'))
        self.client.force_login(self.staff.user)
        self.assertNotContains(self.client.get(reverse('staff:home')), reverse('crm:pipeline'))
