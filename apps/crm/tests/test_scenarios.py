"""The three customer stories, imports, reports and configuration, through the same pages people use."""
import csv
import io
import json
import re
from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from apps.crm.models import (
    AMCContract, Account, Activity, BusinessUnit, Contact, Lead, LeadSource, LostReason, Opportunity, Product, Quotation, SiteSurvey, UnitMember,
)
from apps.crm.services import inbound, leads, quotations, reports
from apps.projects.models import Project, ProjectType

from .base import CRMTestCase


class StoryTests(CRMTestCase):
    def go(self, person):
        self.client.force_login(getattr(person, 'user', person))

    def post(self, page, /, *args, **data):
        response = self.client.post(reverse(f'crm:{page}', args=args), data)
        self.assertIn(response.status_code, (200, 302), response.content[:2000] if response.status_code != 422 else response.context.get('form') and response.context['form'].errors)
        return response

    def lines(self, *rows, submit=True, **data):
        today = timezone.localdate()
        result = {'subject': 'Offer', 'issue_date': today, 'valid_until': today + timedelta(days=15), 'discount_percent': 0,
                  'lines-TOTAL_FORMS': len(rows), 'lines-INITIAL_FORMS': 0, **data, **({'submit': '1'} if submit else {})}
        for index, row in enumerate(rows):
            result.update({f'lines-{index}-{key}': value for key, value in row.items()})
        return result

    def move(self, deal, name, **data):
        self.post('opportunity_move', deal.pk, stage=deal.unit.stages.get(name=name).pk, **data)
        deal.refresh_from_db()
        self.assertEqual(deal.stage.name, name)

    def test_hvac_from_enquiry_to_service_contract(self):
        self.member(self.hvac, self.seller)
        self.go(self.manager)
        self.post('lead_add', unit=self.hvac.pk, name='Dr. Rahman', company='Lalon University', phone='01711000001', priority='high',
                  requirement='Chiller for the library', **{f'q-{self.hvac.pk}-capacity_tr': '120', f'q-{self.hvac.pk}-site_type': 'University'})
        lead = Lead.objects.get()
        leads_owner = lead.owner
        self.go(leads_owner)
        self.post('log_call', 'lead', lead.pk, outcome='connected')
        self.post('lead_convert', lead.pk, account='new', contact='new', amount='4500000', deal_name='Library chiller', stage=self.hvac.stages.first().pk)
        deal = Opportunity.objects.get()
        self.assertEqual((deal.account.name, deal.contact.name, deal.owner), ('Lalon University', 'Dr. Rahman', leads_owner))
        self.move(deal, 'Site Survey Scheduled')
        self.go(self.boss)
        when = timezone.localtime() + timedelta(days=1)
        self.client.post(f"{reverse('crm:survey_add')}?opportunity={deal.pk}", {'opportunity': deal.pk, 'engineer': self.engineer.pk, 'scheduled_at': f'{when:%Y-%m-%dT%H:%M}'})
        survey = SiteSurvey.objects.get()
        self.go(self.engineer)
        self.post('survey_complete', survey.pk, **{'check-0': 'on', 'findings': 'Roof is fine'})
        self.go(leads_owner)
        self.move(deal, 'Survey Done')
        self.post('quotation_add', **self.lines(
            {'description': 'Chiller 120 TR', 'quantity': 1, 'unit_price': 4000000, 'discount_percent': 5}, {'description': 'Installation', 'quantity': 1, 'unit_price': 500000},
            unit=self.hvac.pk, account=deal.account_id, opportunity=deal.pk, owner=leads_owner.pk))
        quote = Quotation.objects.get()
        self.assertEqual((quote.status, quote.grand_total), ('approved', Decimal('4300000.00')))
        self.post('quotation_mark_sent', quote.pk, channel='email')
        self.move(deal, 'Proposal / BOQ Sent')
        Opportunity.objects.filter(pk=deal.pk).update(expected_close=timezone.localdate())
        self.move(deal, 'Negotiation')
        response = self.client.post(reverse('crm:opportunity_move', args=[deal.pk]), {'stage': self.hvac.stages.get(name='Won').pk}, headers={'accept': 'application/json'})
        self.assertEqual(response.status_code, 422)  # nothing is won without an accepted quotation
        self.post('quotation_answer', quote.pk, answer='accepted')
        self.move(deal, 'Won')
        self.assertEqual(deal.amount, Decimal('4300000.00'))
        kind = ProjectType.objects.create(name='HVAC installation')
        for _ in range(2):
            self.post('opportunity_project', deal.pk, project_type=kind.pk, start_date=timezone.localdate(), location='Kushtia')
        self.assertEqual(Project.objects.get().client_name, 'Lalon University')
        self.go(self.boss)
        today = timezone.localdate()
        self.post('contract_add', unit=self.hvac.pk, account=deal.account_id, opportunity=deal.pk, title='Chiller care', start_date=today,
                  end_date=today + timedelta(days=364), value=120000, visits_per_year=4, sla_hours=24, owner=leads_owner.pk, engineer=self.engineer.pk)
        self.assertEqual(AMCContract.objects.get().visits.count(), 4)
        timeline = ' '.join(Activity.objects.filter(account=deal.account).values_list('summary', flat=True))
        for text in ('Project created', 'accepted by the customer', 'Won'):
            self.assertIn(text, timeline)

    def test_display_repeat_customer_who_never_answers(self):
        account = self.account('Cafe Rio', owner=self.seller)
        contact = Contact.objects.create(tenant=self.tenant, account=account, name='Rio')
        contact.phones.create(tenant=self.tenant, number='+8801711000002')
        self.go(self.seller)
        self.post('lead_add', unit=self.display.pk, name='Rio', phone='01711000002', has_whatsapp='on', priority='normal', source=LeadSource.objects.get(tenant=self.tenant, code='whatsapp').pk,
                  **{f'q-{self.display.pk}-model': 'OH75A', f'q-{self.display.pk}-size_inch': '75'})
        lead = Lead.objects.get()
        self.assertEqual(leads.matches(lead)[0], [account])
        for attempt in range(1, 4):
            self.post('log_call', 'lead', lead.pk, outcome='no_answer')
            lead.refresh_from_db()
            due = lead.next_followup_at
            if attempt < 3:
                self.assertEqual((timezone.localtime(due).date() - timezone.localdate()).days, 2)
        page = self.client.get(lead.get_absolute_url())
        self.assertContains(page, '3 calls without an answer')
        self.assertRegex(page.content.decode(), rf'value="{self.no_response.pk}"\s+selected')
        self.post('lead_lost', lead.pk, reason=self.no_response.pk)
        lead.refresh_from_db()
        self.assertEqual((lead.status, lead.lost_reason), ('lost', self.no_response))

    def test_emart_bulk_order_needs_approval_and_no_project(self):
        product = self.product(price='450')
        account = self.account('Bright Ltd', owner=self.seller)
        self.go(self.seller)
        self.post('opportunity_add', unit=self.emart.pk, name='400 panels', account=account.pk, amount=180000, owner=self.seller.pk)
        deal = Opportunity.objects.get()
        self.post('quotation_add', **self.lines({'product': product.pk, 'description': 'LED panel', 'quantity': 400, 'unit_price': 450, 'discount_percent': 18},
                                                unit=self.emart.pk, account=account.pk, opportunity=deal.pk, owner=self.seller.pk))
        quote = Quotation.objects.get()
        self.assertEqual((quote.status, quote.grand_total), ('pending', Decimal('147600.00')))
        self.assertEqual(self.client.post(reverse('crm:quotation_decide', args=[quote.pk]), {'decision': 'approve'}).status_code, 403)
        self.go(self.manager)
        self.assertContains(self.client.get(quote.get_absolute_url()), 'Waiting for approval: 18')
        self.post('quotation_decide', quote.pk, decision='approve')
        self.go(self.seller)
        self.post('quotation_mark_sent', quote.pk, channel='whatsapp')
        self.move(deal, 'Quoted')
        self.post('quotation_answer', quote.pk, answer='accepted')
        self.move(deal, 'Won')
        self.assertNotContains(self.client.get(deal.get_absolute_url()), 'installation team')
        self.assertFalse(Project.objects.exists())

    def test_same_form_twice_in_an_hour_is_one_lead(self):
        key, _ = inbound.create_key(self.tenant, name='Display', unit=self.display, source=self.website)
        for _ in range(2):
            inbound.receive(key, __import__('secrets').token_hex(16), '', json.dumps({'name': 'Rio', 'phone': '01711000002', 'message': 'Price?'}).encode())
        lead = Lead.objects.get()
        self.go(self.boss)
        self.assertContains(self.client.get(lead.get_absolute_url()), 'Repeat enquiry \u00d72')


class ImportTests(CRMTestCase):
    def upload(self, kind, text, name='data.csv'):
        self.client.force_login(self.boss)
        response = self.client.post(reverse('crm:import', args=[kind]), {'file': SimpleUploadedFile(name, text.encode())})
        return response

    LEADS = 'Customer Name,Mobile,Business unit,Budget\nKarim,01711000001,HVAC,"1,00,000"\nKarim again,+8801711000001,HVAC,5\nBad,12,HVAC,1\nNo unit,01711000003,Moon,1\n'

    def step(self, url, action, mapping, **data):
        return self.client.post(url, {**{f'map-{key}': value for key, value in mapping.items()}, 'action': action, 'policy': 'skip', **data})

    def test_check_saves_nothing_then_good_rows_come_in(self):
        url = self.upload('leads', self.LEADS)['Location']
        mapping = {'name': 0, 'phone': 1, 'unit': 2, 'budget': 3}
        page = self.client.get(url)
        self.assertEqual({field['key']: field['column'] for field in page.context['fields'] if field['column'] is not None}, mapping)
        checked = self.step(url, 'check', mapping)
        self.assertFalse(Lead.objects.exists())
        result = checked.context['result']
        self.assertEqual((result['created'], result['skipped'], [row[0] for row in result['errors']]), (1, 1, [4, 5]))
        problems = self.step(url, 'errors', mapping).content.decode('utf-8-sig')
        self.assertIn('Moon', problems)
        done = self.client.get(self.step(url, 'import', mapping)['Location'])
        self.assertContains(done, 'Bad')
        lead = Lead.objects.get()
        self.assertEqual((lead.name, lead.phone, lead.budget), ('Karim', '+8801711000001', Decimal('100000')))

    def test_the_file_of_somebody_else_stays_closed(self):
        url = self.upload('leads', self.LEADS)['Location']
        self.client.force_login(self.manager.user)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.staff.user)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_broken_files_get_an_explanation(self):
        for name, text in (('a.csv', ''), ('a.csv', 'only,heading\n'), ('a.xlsx', 'no zip'), ('a.exe', 'x,y\n1,2'), ('a.csv', 'name\n' + 'x\n' * 5001)):
            with self.subTest(name=name, size=len(text)):
                self.assertEqual(self.upload('leads', text, name).status_code, 422)

    def test_product_price_list_updates_prices(self):
        old = self.product(self.display, sku='OH75A', price='100')
        url = self.upload('products', 'Model,Product name,Price,Unit\nOH75A,Outdoor 75,"৳ 2,50,000",Display\nOH55A,Outdoor 55,,display\n')['Location']
        self.step(url, 'import', {'sku': 0, 'name': 1, 'price': 2, 'unit': 3}, policy='update')
        self.assertEqual((old.price_on(), Product.objects.get(sku='OH75A').name, Product.objects.get(sku='OH55A').price_on()), (Decimal('250000.00'), 'Outdoor 75', None))


class ReportTests(CRMTestCase):
    def setUp(self):
        super().setUp()
        now = timezone.now()
        won, lost = self.hvac.stages.get(is_won=True), self.hvac.stages.get(is_lost=True)
        for index in range(3):
            Lead.objects.create(tenant=self.tenant, unit=self.hvac, name=f'L{index}', phone=f'+880171100000{index}', owner=self.seller, source=self.website, responded_at=now, assigned_at=now)
        for amount, stage, reason in ((100000, won, None), (50000, lost, self.no_response), (70000.55, None, None)):
            deal = self.deal(owner=self.seller, amount=Decimal(str(amount)), stage=stage)
            deal.source, deal.lost_reason, deal.expected_close = self.website, reason, timezone.localdate()
            deal.closed_at = now if stage else None
            deal.save()
        quote = quotations.create(self.tenant, unit=self.hvac, account=self.account(), actor=self.seller.user, owner=self.seller, subject='S', lines=[self.line(1, 10)])
        quotations.mark_sent(quotations.submit(quote, actor=self.boss), actor=self.boss)
        today = timezone.localdate()
        AMCContract.objects.create(tenant=self.tenant, unit=self.hvac, account=self.account(), number='AMC-1', title='x', start_date=today - timedelta(days=300), end_date=today, value=9000, owner=self.seller)

    def number(self, value):
        value = re.sub(r'[^\d.\-]', '', str(value))
        return Decimal(value) if value else None

    def test_page_csv_xlsx_and_pdf_hold_the_same_rows(self):
        from openpyxl import load_workbook
        from pypdf import PdfReader
        self.client.force_login(self.boss)
        for key in reports.TITLES:
            with self.subTest(key):
                url = reverse('crm:report', args=[key]) + '?period=year'
                page = self.client.get(url)
                table = [row['cells'] for row in page.context['rows']] + ([page.context['total']] if page.context['total'] else [])
                self.assertTrue(table)
                rows = list(csv.reader(io.StringIO(self.client.get(url + '&export=csv').getvalue().decode('utf-8-sig'))))
                sheet = [list(row) for row in load_workbook(io.BytesIO(self.client.get(url + '&export=xlsx').content)).active.iter_rows(values_only=True)]
                pdf = ' '.join(part.extract_text() for part in PdfReader(io.BytesIO(self.client.get(url + '&export=pdf').content)).pages)
                self.assertEqual((len(rows), len(sheet)), (len(table) + 1, len(table) + 1))
                self.assertEqual(rows[0], sheet[0])
                for shown, text, cells in zip(table, rows[1:], sheet[1:]):
                    self.assertEqual((shown[0][0], shown[0][0]), (text[0], cells[0]))
                    self.assertIn(shown[0][0].split()[0], pdf)
                    for (value, kind), one, two in zip(shown[1:], text[1:], cells[1:]):
                        if kind != 'text' and value is not None:
                            self.assertEqual((self.number(one), round(Decimal(str(two)), 2)), (Decimal(value), round(Decimal(value), 2)))

    def test_known_numbers(self):
        scope = reports.Scope(self.boss, self.tenant, timezone.localdate() - timedelta(days=5), timezone.localdate())
        row = reports.leaderboard(scope).rows[0]
        self.assertEqual(row, ['Sumon Test', 3, 1, 1, Decimal('50.0'), Decimal('100000.00'), Decimal('70000.55')])
        self.assertEqual(reports.forecast(scope).rows[0][3], Decimal('3500.03'))

    def test_other_teams_are_not_counted_and_export_needs_the_right(self):
        self.client.force_login(self.outsider.user)
        page = self.client.get(reverse('crm:report', args=['leaderboard']))
        self.assertEqual(page.context['rows'], [])
        self.assertEqual(self.client.get(reverse('crm:report', args=['leaderboard']) + '?export=csv').status_code, 403)


class ConfigurationTests(CRMTestCase):
    def unit_data(self, unit, **changes):
        page = self.client.get(reverse('settings:crm_unit', args=[unit.pk]))
        data = {key: page.context[f'{key}_json'] for key in ('stages', 'questions', 'members')}
        return {**data, 'name': unit.name, 'quote_prefix': unit.quote_prefix, 'is_active': 'on', 'checklist': 'One\nTwo', **changes}

    def test_unit_editor(self):
        self.client.force_login(self.boss)
        url = reverse('settings:crm_unit', args=[self.emart.pk])
        data = self.unit_data(self.emart)
        stages = json.loads(data['stages'])
        stages.insert(1, {'id': '', 'name': 'Sample sent', 'probability': '40', 'sla_days': '3', 'required': ['amount'], 'outcome': ''})
        response = self.client.post(url, {**data, 'stages': json.dumps(stages), 'members': json.dumps([{'id': '', 'employee': str(self.seller.pk), 'cities': 'Dhaka', 'receives': True}])})
        self.assertEqual(response.status_code, 302, response.context and response.context.get('error'))
        self.assertEqual(list(self.emart.stages.values_list('name', flat=True)), ['New', 'Sample sent', 'Quoted', 'Won', 'Lost'])
        self.assertEqual(UnitMember.objects.get().employee, self.seller)
        for broken in ([stage for stage in stages if stage['outcome'] != 'won'], [*stages, {**stages[0], 'id': ''}]):
            self.assertEqual(self.client.post(url, {**self.unit_data(self.emart), 'stages': json.dumps(broken)}).status_code, 422)

    def test_a_stage_in_use_stays(self):
        self.deal(unit=self.emart)
        self.client.force_login(self.boss)
        data = self.unit_data(self.emart)
        data['stages'] = json.dumps(json.loads(data['stages'])[1:])
        response = self.client.post(reverse('settings:crm_unit', args=[self.emart.pk]), data)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.emart.stages.count(), 4)

    def test_lists(self):
        self.client.force_login(self.boss)
        url = reverse('settings:crm_lists')
        rows = {name: json.loads(text) for name, _, text in self.client.get(url).context['lists']}
        next(row for row in rows['sources'] if row['name'] == 'Website')['name'] = 'Main website'
        rows['reasons'].append({'id': '', 'name': 'No budget this year', 'active': True})
        self.assertEqual(self.client.post(url, {name: json.dumps(value) for name, value in rows.items()}).status_code, 302)
        self.assertTrue(LeadSource.objects.filter(tenant=self.tenant, code='website', name='Main website').exists())
        self.assertTrue(LostReason.objects.filter(tenant=self.tenant, name='No budget this year').exists())
        self.assertEqual(BusinessUnit.objects.filter(tenant=self.other_tenant).count(), 4)
        self.assertFalse(Account.objects.exists())
