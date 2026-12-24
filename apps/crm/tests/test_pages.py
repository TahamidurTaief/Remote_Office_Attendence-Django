"""Every page opens for the people who may see it, and for nobody else."""
import io
from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent, TrashEntry
from apps.crm.models import (
    AMCContract, AMCVisit, Account, Attachment, BusinessUnit, Contact, ContactPhone, FollowUp, Lead, Opportunity, Quotation, SavedView,
    ServiceTicket, SiteSurvey,
)
from apps.crm.services import activities, quotations, service_desk

from .base import CRMTestCase

LISTS = ('overview', 'lead_list', 'pipeline', 'account_list', 'contact_list', 'quotation_list', 'service', 'contract_list', 'ticket_list',
         'followups', 'activities', 'product_list', 'reports')
FORMS = ('lead_add', 'opportunity_add', 'account_add', 'contact_add', 'quotation_add', 'contract_add', 'ticket_add', 'survey_add', 'product_add')


class Records(CRMTestCase):
    """One of everything, owned by ``seller``; the service jobs belong to ``engineer``."""

    def setUp(self):
        super().setUp()
        self.records = self.make(self.tenant, self.hvac, self.seller, self.engineer)

    def make(self, tenant, unit, owner=None, engineer=None):
        user = owner.user if owner else self.boss
        account = Account.objects.create(tenant=tenant, name=f'Customer of {tenant.name}', owner=owner, phone='+8801711111111')
        contact = Contact.objects.create(tenant=tenant, account=account, name='Karim', email='karim@example.test', created_by=user)
        ContactPhone.objects.create(tenant=tenant, contact=contact, number='+8801711111112')
        lead = Lead.objects.create(tenant=tenant, unit=unit, name='Rahim', phone='+8801722222222', owner=owner, requirement='<script>alert(1)</script>')
        deal = Opportunity.objects.create(tenant=tenant, unit=unit, stage=unit.stages.first(), name='Chiller', account=account, contact=contact,
                                          owner=owner, amount=Decimal('1245000'))
        quote = quotations.create(tenant, unit=unit, account=account, actor=user, owner=owner, opportunity=deal, contact=contact,
                                  subject='Chiller', lines=[self.line(1, 1245000, description='Chiller 100 TR')])
        today = timezone.localdate()
        contract = service_desk.create_contract(AMCContract(
            tenant=tenant, unit=unit, account=account, title='Care', start_date=today, end_date=today + timedelta(days=364), value=50000,
            owner=owner, engineer=engineer), actor=user)
        ticket = service_desk.open_ticket(ServiceTicket(tenant=tenant, account=account, contract=contract, title='Noise', engineer=engineer), actor=user)
        survey = service_desk.save_survey(SiteSurvey(tenant=tenant, opportunity=deal, engineer=engineer, scheduled_at=timezone.now()), actor=user)
        followup = activities.plan(lead, 'Call', timezone.now(), assignee=owner, actor=user)
        product = self.product(unit)
        return {'lead': lead, 'opportunity': deal, 'account': account, 'contact': contact, 'quotation': quote, 'contract': contract,
                'visit': contract.visits.first(), 'ticket': ticket, 'survey': survey, 'followup': followup, 'product': product}

    DETAILS = ('lead', 'opportunity', 'account', 'contact', 'quotation', 'contract', 'visit', 'ticket', 'survey')


class PageTests(Records):
    def test_administrator_opens_everything(self):
        self.client.force_login(self.boss)
        urls = [reverse(f'crm:{name}') for name in (*LISTS, *FORMS)]
        urls += [reverse(f'crm:{name}_detail', args=[self.records[name].pk]) for name in self.DETAILS]
        urls += [reverse(f'crm:{name}_edit', args=[self.records[name].pk]) for name in self.DETAILS]
        urls += [reverse('crm:report', args=[key]) for key in ('win-loss', 'sources', 'leaderboard', 'forecast', 'aging', 'turnaround', 'renewals', 'first-response')]
        urls += [reverse('crm:import', args=[kind]) for kind in ('leads', 'accounts', 'contacts', 'products')]
        urls += [reverse(f'settings:{name}') for name in ('crm', 'crm_units', 'crm_lists', 'integrations')]
        urls += [reverse('settings:crm_unit', args=[self.hvac.pk]), reverse('crm:quotation_pdf', args=[self.records['quotation'].pk])]
        for url in urls:
            with self.subTest(url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, '<script>alert(1)</script>') if 'html' in response['Content-Type'] else None

    def test_empty_company_shows_empty_states(self):
        Lead.objects.all().update(is_trashed=True)
        Opportunity.objects.all().update(is_trashed=True)
        self.client.force_login(self.boss)
        self.assertContains(self.client.get('/crm/leads/'), 'Nothing here yet')
        self.assertContains(self.client.get('/crm/leads/?q=zzz'), 'Nothing matches')
        self.assertContains(self.client.get('/crm/pipeline/'), 'No deals in HVAC')

    def test_role_matrix(self):
        expected = {  # person: (sales pages, service pages, settings)
            self.manager: (200, 200, None), self.seller: (200, None, 403), self.engineer: (403, 200, 403), self.staff: (403, 403, 403)}
        for person, (sales, service, settings) in expected.items():
            self.client.force_login(person.user)
            for name, status in (('lead_list', sales), ('pipeline', sales), ('service', service), ('ticket_list', service)):
                if status:
                    with self.subTest(person=str(person), page=name):
                        self.assertEqual(self.client.get(reverse(f'crm:{name}')).status_code, status)
            if settings:
                self.assertEqual(self.client.get(reverse('settings:crm_units')).status_code, settings)

    def test_anonymous_is_sent_to_login(self):
        for url in ('/crm/', '/crm/leads/', f"/crm/quotations/{self.records['quotation'].pk}/pdf/"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn('login', response['Location'])


class IsolationTests(Records):
    def setUp(self):
        super().setUp()
        unit = BusinessUnit.objects.get(tenant=self.other_tenant, code='hvac')
        self.foreign = self.make(self.other_tenant, unit)

    ACTIONS = {
        'lead': ('lead_assign', 'lead_qualify', 'lead_lost', 'lead_reopen', 'lead_convert', 'lead_delete'),
        'opportunity': ('opportunity_move', 'opportunity_project', 'opportunity_delete'),
        'account': ('account_delete',), 'contact': ('contact_delete',),
        'quotation': ('quotation_submit', 'quotation_decide', 'quotation_withdraw', 'quotation_send', 'quotation_mark_sent', 'quotation_answer',
                      'quotation_revise', 'quotation_clone', 'quotation_delete'),
        'contract': ('contract_renew', 'contract_delete'), 'visit': ('visit_complete',), 'ticket': ('ticket_status', 'ticket_delete'),
        'survey': ('survey_complete', 'survey_cancel')}

    def assert_hidden(self, records):
        for name in self.DETAILS:
            pk = records[name].pk
            for url in (reverse(f'crm:{name}_detail', args=[pk]), reverse(f'crm:{name}_edit', args=[pk])):
                with self.subTest(url):
                    self.assertEqual(self.client.get(url).status_code, 404)
            for action in self.ACTIONS[name]:
                with self.subTest(action):
                    self.assertEqual(self.client.post(reverse(f'crm:{action}', args=[pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('crm:quotation_pdf', args=[records['quotation'].pk])).status_code, 404)
        for kind in ('lead', 'opportunity', 'account', 'contact'):
            for action in ('log_call', 'log_activity', 'plan_followup'):
                self.assertEqual(self.client.post(reverse(f'crm:{action}', args=[kind, records[kind].pk])).status_code, 404)
        for kind in ('lead', 'opportunity', 'account', 'survey', 'visit', 'ticket'):
            self.assertEqual(self.client.post(reverse('crm:upload', args=[kind, records[kind].pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('crm:followup_action', args=[records['followup'].pk, 'done'])).status_code, 404)

    def test_other_company_does_not_exist_even_for_an_administrator(self):
        self.client.force_login(self.boss)
        self.assert_hidden(self.foreign)
        self.assertEqual(self.client.get(reverse('crm:product_edit', args=[self.foreign['product'].pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('settings:crm_unit', args=[self.foreign['lead'].unit_id])).status_code, 404)
        for name in ('lead_list', 'pipeline', 'account_list', 'contact_list', 'quotation_list', 'contract_list', 'ticket_list', 'followups', 'activities', 'service', 'overview'):
            with self.subTest(name):
                self.assertNotContains(self.client.get(reverse(f'crm:{name}') + '?tab=all'), 'Customer of Rival')
        for kind in ('account', 'contact', 'deal', 'contract', 'product'):
            ids = {item['id'] for item in self.client.get(reverse('crm:pick', args=[kind])).json()['items']}
            self.assertNotIn(self.foreign[{'deal': 'opportunity'}.get(kind, kind)].pk, ids)

    def test_colleague_without_access_gets_404(self):
        self.client.force_login(self.outsider.user)
        for name in ('lead', 'opportunity', 'account', 'contact', 'quotation'):
            with self.subTest(name):
                self.assertEqual(self.client.get(reverse(f'crm:{name}_detail', args=[self.records[name].pk])).status_code, 404)
        self.assertNotContains(self.client.get('/crm/leads/'), 'Rahim')
        self.assertNotIn(b'Rahim', self.client.get('/crm/leads/?export=csv').getvalue())

    def test_foreign_ids_in_forms_are_refused(self):
        self.client.force_login(self.boss)
        response = self.client.post(reverse('crm:opportunity_add'), {'name': 'X', 'unit': self.hvac.pk, 'account': self.foreign['account'].pk, 'amount': 1})
        self.assertEqual(response.status_code, 422)
        response = self.client.post(reverse('crm:opportunity_edit', args=[self.records['opportunity'].pk]), {
            'name': 'X', 'account': self.records['account'].pk, 'amount': 1, 'tenant': self.other_tenant.pk, 'stage': 1, 'probability': 100, 'closed_at': '2026-01-01'})
        deal = Opportunity.objects.get(pk=self.records['opportunity'].pk)
        self.assertEqual((response.status_code, deal.name, deal.tenant_id, deal.probability, deal.closed_at),
                         (302, 'X', self.tenant.pk, self.records['opportunity'].probability, None))

    def test_trashed_records_are_gone_everywhere(self):
        self.client.force_login(self.boss)
        lead = self.records['lead']
        self.assertEqual(self.client.post(reverse('crm:lead_delete', args=[lead.pk])).status_code, 302)
        self.assertEqual(self.client.get(lead.get_absolute_url()).status_code, 404)
        self.client.get('/crm/')  # shows the confirmation, which names the lead
        for url in ('/crm/leads/?tab=all', '/crm/leads/?tab=all&export=csv', '/crm/follow-ups/', '/crm/'):
            with self.subTest(url):
                self.assertNotContains(self.client.get(url), 'Rahim')
        self.assertTrue(AuditEvent.objects.filter(object_id=str(lead.pk), action='deleted').exists() or TrashEntry.objects.filter(object_id=str(lead.pk)).exists())


class WorkflowTests(Records):
    def post(self, page, /, *args, follow=True, **data):
        return self.client.post(reverse(f'crm:{page}', args=args), data, follow=follow)

    def test_lead_form_asks_the_questions_of_its_unit(self):
        self.client.force_login(self.seller.user)
        response = self.client.post(reverse('crm:lead_add'), {
            'unit': self.hvac.pk, 'name': 'লালন', 'phone': '01733-333333', 'priority': 'normal', f'q-{self.hvac.pk}-capacity_tr': 'lots'})
        self.assertEqual(response.status_code, 422)
        response = self.client.post(reverse('crm:lead_add'), {
            'unit': self.hvac.pk, 'name': 'লালন', 'phone': '01733-333333', 'priority': 'normal', f'q-{self.hvac.pk}-capacity_tr': '120', 'tag_names': 'Hot, vip'}, follow=True)
        lead = Lead.objects.get(phone='+8801733333333')
        self.assertContains(response, 'লালন')
        self.assertEqual((lead.details, lead.owner, lead.tags.count()), ({'capacity_tr': '120'}, self.seller, 2))

    def test_call_is_one_post_and_moves_the_lead(self):
        self.client.force_login(self.seller.user)
        lead = self.records['lead']
        self.post('log_call', 'lead', lead.pk, outcome='connected')
        lead.refresh_from_db()
        self.assertEqual(lead.status, Lead.CONTACTED)
        self.assertIsNotNone(lead.responded_at)

    def test_a_long_column_loads_more_and_keeps_the_filter(self):
        stage = self.hvac.stages.first()
        for number in range(34):  # one more "Chiller" comes with the records
            self.deal(owner=self.seller, stage=stage, name=f'Chiller {number:02d}')
        self.client.force_login(self.seller.user)
        url = reverse('crm:pipeline')
        page = self.client.get(url, {'unit': self.hvac.pk})
        self.assertContains(page, 'Load more')
        more = self.client.get(url, {'unit': self.hvac.pk, 'stage': stage.pk, 'offset': 30, 'q': 'Chiller'}, headers={'HX-Request': 'true'})
        self.assertContains(more, 'data-deal=', count=5)
        first = self.client.get(url, {'unit': self.hvac.pk, 'stage': stage.pk, 'offset': 0, 'q': 'Chiller'}, headers={'HX-Request': 'true'})
        self.assertContains(first, 'q=Chiller')

    def test_board_move_rolls_back_with_a_reason(self):
        self.client.force_login(self.seller.user)
        deal = self.records['opportunity']
        done = self.hvac.stages.get(name='Survey Done')
        response = self.client.post(reverse('crm:opportunity_move', args=[deal.pk]), {'stage': done.pk}, headers={'accept': 'application/json'})
        self.assertEqual(response.status_code, 422)
        self.assertIn('completed site survey', response.json()['error'])
        second = self.hvac.stages.get(name='Contacted')
        response = self.client.post(reverse('crm:opportunity_move', args=[deal.pk]), {'stage': second.pk}, headers={'accept': 'application/json'})
        self.assertEqual(response.json()['columns'][str(second.pk)]['count'], 1)

    def test_followup_done_and_undone(self):
        self.client.force_login(self.seller.user)
        item = self.records['followup']
        response = self.client.post(reverse('crm:followup_action', args=[item.pk, 'done']), headers={'hx-request': 'true'})
        self.assertContains(response, 'Undo')
        self.client.post(reverse('crm:followup_action', args=[item.pk, 'undo']), headers={'hx-request': 'true'})
        item.refresh_from_db()
        self.assertEqual(item.status, FollowUp.OPEN)

    def test_quotation_from_form_to_pdf(self):
        self.client.force_login(self.seller.user)
        data = {'unit': self.hvac.pk, 'account': self.records['account'].pk, 'subject': 'এসি স্থাপন', 'valid_until': timezone.localdate() + timedelta(days=9),
                'issue_date': timezone.localdate(), 'discount_percent': '0', 'owner': self.seller.pk, 'terms': 'মূল্য ভ্যাট ছাড়া', 'lines-TOTAL_FORMS': 2,
                'lines-INITIAL_FORMS': 0, 'lines-0-description': 'চিলার', 'lines-0-quantity': '2', 'lines-0-unit_price': '1000.50',
                'lines-1-description': 'Pipe', 'lines-1-quantity': '1', 'lines-1-unit_price': '99', 'lines-1-tax_percent': '10', 'submit': '1'}
        response = self.client.post(reverse('crm:quotation_add'), data)
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context['form'].errors)
        quote = Quotation.objects.latest('pk')
        self.assertEqual((quote.grand_total, quote.status), (Decimal('2109.90'), 'approved'))
        pdf = self.client.get(reverse('crm:quotation_pdf', args=[quote.pk]))
        self.assertTrue(pdf.content.startswith(b'%PDF-'))
        self.assertIn(b'/FontFile2', pdf.content)  # a Bangla font is embedded
        self.assertIn('attachment', pdf['Content-Disposition'])

    def test_line_errors_keep_what_was_typed(self):
        self.client.force_login(self.seller.user)
        response = self.client.post(reverse('crm:quotation_add'), {
            'unit': self.hvac.pk, 'account': self.records['account'].pk, 'subject': 'S', 'valid_until': timezone.localdate(), 'issue_date': timezone.localdate(),
            'discount_percent': 0, 'lines-TOTAL_FORMS': 1, 'lines-INITIAL_FORMS': 0, 'lines-0-description': 'Typed text', 'lines-0-quantity': '-3', 'lines-0-unit_price': '1'})
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, 'Typed text', status_code=422)

    def test_uploads_are_checked_by_content(self):
        self.client.force_login(self.seller.user)
        url = reverse('crm:upload', args=['lead', self.records['lead'].pk])
        for name, content in (('virus.exe', b'MZ'), ('photo.png', b'<html>'), ('page.html', b'<html>'), ('fake.pdf', b'<script>'), ('x.docx', b'PK')):
            with self.subTest(name):
                self.assertEqual(self.client.post(url, {'files': SimpleUploadedFile(name, content)}, headers={'accept': 'application/json'}).status_code, 422)
        self.assertFalse(Attachment.objects.exists())
        self.assertEqual(self.client.post(url, {'files': SimpleUploadedFile('offer.pdf', b'%PDF-1.4 x')}, headers={'accept': 'application/json'}).status_code, 200)
        item = Attachment.objects.get()
        self.addCleanup(item.file.delete, save=False)
        response = self.client.get(item.file.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment', response['Content-Disposition'])
        self.assertEqual(response.getvalue(), b'%PDF-1.4 x')  # reading to the end closes the file; Windows cannot delete an open one
        self.client.force_login(self.outsider.user)
        self.assertEqual(self.client.get(item.file.url).status_code, 404)

    def test_engineer_finishes_a_visit_once(self):
        self.client.force_login(self.engineer.user)
        visit = self.records['visit']
        for _ in range(2):  # the phone may send the same report again after a lost connection
            response = self.client.post(reverse('crm:visit_complete', args=[visit.pk]), {'report': 'Cleaned'}, headers={'accept': 'application/json'})
            self.assertEqual(response.json()['ok'], True)
        self.assertEqual(AMCVisit.objects.get(pk=visit.pk).status, 'done')

    def test_saved_view_keeps_only_known_filters(self):
        self.client.force_login(self.seller.user)
        self.post('save_view', page='lead_list', name='Mine', query='?q=x&evil=1&tab=open', shared='1')
        view = SavedView.objects.get()
        self.assertEqual((view.query, view.is_shared), ('q=x&tab=open', False))
        self.client.force_login(self.colleague.user)
        self.post('delete_view', view.pk)
        self.assertTrue(SavedView.objects.exists())

    def test_bulk_ignores_rows_of_others(self):
        other = Lead.objects.create(tenant=self.tenant, unit=self.hvac, name='Foreign', phone='+8801799999999', owner=self.outsider)
        self.client.force_login(self.seller.user)
        self.post('lead_bulk', action='lost', reason=self.no_response.pk, ids=[self.records['lead'].pk, other.pk])
        other.refresh_from_db()
        self.assertEqual(other.status, Lead.NEW)
        self.assertEqual(Lead.objects.get(pk=self.records['lead'].pk).status, Lead.LOST)

    def test_duplicate_account_is_asked_once(self):
        self.client.force_login(self.seller.user)
        data = {'name': 'customer of ' + self.tenant.name, 'account_type': 'corporate', 'credit_status': 'ok'}
        self.assertContains(self.client.post(reverse('crm:account_add'), data), 'may already exist')
        self.assertEqual(self.client.post(reverse('crm:account_add'), {**data, 'confirmed': '1'}).status_code, 302)

    def test_phone_is_found_however_it_is_typed(self):
        self.client.force_login(self.seller.user)
        for text in ('+8801722222222', '01722-222222', '8801722222222', '1722222', '০১৭২২২২২২২২'):
            with self.subTest(text):
                self.assertContains(self.client.get('/crm/leads/', {'q': text}), 'Rahim')

    def test_exports_hold_the_filtered_rows_and_no_formulas(self):
        Lead.objects.create(tenant=self.tenant, unit=self.hvac, name='=HYPERLINK("x")', phone='+8801788888888', owner=self.seller)
        self.client.force_login(self.seller.user)  # a sales person may not take the list out of the system
        self.assertEqual(self.client.get('/crm/leads/?export=csv').status_code, 403)
        self.client.force_login(self.manager.user)
        text = self.client.get('/crm/leads/?export=csv').getvalue().decode('utf-8-sig')
        self.assertIn("'=HYPERLINK", text)
        self.assertEqual(len(text.strip().splitlines()), 3)
        self.assertNotIn('HYPERLINK', self.client.get('/crm/leads/?export=csv&q=Rahim').getvalue().decode())
        from openpyxl import load_workbook
        sheet = load_workbook(io.BytesIO(self.client.get('/crm/leads/?export=xlsx').content)).active
        self.assertEqual(sheet.max_row, 3)
