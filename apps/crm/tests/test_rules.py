"""Money, phone numbers, assignment, duplicates, stages and permissions."""
from datetime import datetime, timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import SimpleTestCase
from django.utils import timezone

from apps.attendance.models import AttendanceAbsentLog
from apps.audit.models import AuditEvent, TrashEntry
from apps.crm.models import AMCContract, Activity, FollowUp, Lead, LostReason, Opportunity, Quotation, UnitMember
from apps.crm.phones import display_phone, normalize_phone, phone_search_digits
from apps.crm.scoping import visible
from apps.crm.services import activities, assignment, leads, pipeline, quotations, records, service_desk
from apps.crm.services.numbers import next_number
from apps.crm.services.totals import amount_in_words, line_total, quote_total
from apps.crm.services.worktime import add_working_minutes
from apps.leave.models import LeaveRequest, LeaveType
from apps.notifications.models import Notification
from apps.projects.models import Project, ProjectType

from .base import CRMTestCase

D = Decimal


class PhoneTests(SimpleTestCase):
    def test_every_way_to_write_a_number_is_stored_the_same(self):
        for raw in ('01712345678', '01712-345678', '8801712345678', '+880 1712 345678', '008801712345678', '+8801712345678',
                    '+880 (0) 1712-345678', '1712345678', '\u09e6\u09e7\u09ed\u09e7\u09e8\u09e9\u09ea\u09eb\u09ec\u09ed\u09ee'):
            self.assertEqual(normalize_phone(raw), '+8801712345678', raw)
        self.assertEqual(normalize_phone('+44 20 7946 0958'), '+442079460958')
        for raw in ('', None, 'abc', '123', '+1'):
            self.assertEqual(normalize_phone(raw), '')
        self.assertEqual(display_phone('+8801712345678'), '01712-345678')

    def test_search_digits(self):
        for raw in ('01712', '+8801712', '8801712', '1712'):
            self.assertEqual(phone_search_digits(raw), '1712')
        self.assertEqual(phone_search_digits('OH75A'), '')


class MoneyTests(SimpleTestCase):
    def test_three_times_a_third(self):
        total = quote_total([{'quantity': 3, 'unit_price': D('33.333')}])
        self.assertEqual((total.subtotal, total.grand), (D('100.00'), D('100.00')))

    def test_tax_is_rounded_per_line_and_the_column_adds_up(self):
        total = quote_total([{'quantity': 1, 'unit_price': D('10.10'), 'tax_percent': D('7.5')}] * 3)
        self.assertEqual([line.tax for line in total.lines], [D('0.76')] * 3)
        self.assertEqual((total.tax, total.grand), (D('2.28'), D('32.58')))

    def test_discounts(self):
        self.assertEqual(line_total(2, 500, 100, 15).total, D('0.00'))
        line = line_total(400, 450, 10, 5, extra_discount=8)
        self.assertEqual((line.gross, line.net, line.tax), (D('180000.00'), D('149040.00'), D('7452.00')))
        total = quote_total([{'quantity': 1, 'unit_price': 100}, {'quantity': 1, 'unit_price': 50}], 10)
        self.assertEqual((total.discount, total.grand), (D('15.00'), D('135.00')))

    def test_nonsense_is_refused(self):
        for args in ((0, 10), (-1, 10), (1, -10), (1, 10, 101), (1, 10, 0, -1)):
            with self.assertRaises(ValueError):
                line_total(*args)

    def test_amount_in_words(self):
        self.assertEqual(amount_in_words(D('1245000')), 'Taka twelve lakh forty five thousand only')
        self.assertEqual(amount_in_words(D('10000001.50')), 'Taka one crore one and fifty paisa only')
        self.assertEqual(amount_in_words(0), 'Taka zero only')


class LeadTests(CRMTestCase):
    def capture(self, **data):
        data = {'name': 'Karim', 'phone': '01711000001', 'source': self.website, **data}
        unit = data.pop('unit', self.display)
        return leads.capture(self.tenant, unit, **data)

    def test_same_person_twice_is_one_lead(self):
        self.member(self.display, self.seller)
        first, created = self.capture(requirement='75 inch')
        self.assertTrue(created)
        again, created = self.capture(phone='+880 1711-000001', requirement='Any news?', email='karim@example.test')
        self.assertFalse(created)
        self.assertEqual(first.pk, again.pk)
        self.assertEqual((again.repeat_count, again.email), (1, 'karim@example.test'))
        self.assertTrue(again.activities.filter(summary='Repeat enquiry \u00d72', body='Any news?').exists())

    def test_other_unit_closed_lead_or_long_ago_is_a_new_lead(self):
        first, _ = self.capture()
        self.assertTrue(self.capture(unit=self.hvac)[1])
        Lead.objects.filter(pk=first.pk).update(last_enquiry_at=timezone.now() - timedelta(days=91))
        second, created = self.capture()
        self.assertTrue(created)
        leads.close_lost(second, self.no_response, actor=self.boss)
        self.assertTrue(self.capture()[1])

    def test_a_way_to_answer_is_required(self):
        with self.assertRaises(ValidationError):
            self.capture(phone='', email='')
        with self.assertRaises(ValidationError):
            self.capture(details={'placement': 'On the moon'})

    def test_round_robin_skips_people_who_are_away(self):
        for person in (self.seller, self.colleague, self.outsider):
            self.member(self.display, person)
        profile = self.colleague.legacy_profile
        AttendanceAbsentLog.objects.create(employee=profile, date=timezone.localdate())
        today = timezone.localdate()
        kind = LeaveType.objects.create(name='Casual', code='CLX') if hasattr(LeaveType, 'code') else LeaveType.objects.create(name='Casual')
        LeaveRequest.objects.bulk_create([LeaveRequest(employee=self.outsider.legacy_profile, leave_type=kind, start_date=today,
                                                       end_date=today, number_of_days=1, reason='x', status='approved')])
        owners = [self.capture(phone=f'0171100001{index}')[0].owner for index in range(3)]
        self.assertEqual(owners, [self.seller] * 3)
        LeaveRequest.objects.all().delete()
        AttendanceAbsentLog.objects.all().delete()
        owners = {self.capture(phone=f'0171100002{index}')[0].owner for index in range(3)}
        self.assertEqual(owners, {self.seller, self.colleague, self.outsider})

    def test_city_decides_first(self):
        self.member(self.hvac, self.seller)
        self.member(self.hvac, self.colleague, cities='Chittagong, Cox\'s Bazar')
        self.assertEqual(self.capture(unit=self.hvac, city='chittagong')[0].owner, self.colleague)

    def test_nobody_available_tells_the_managers(self):
        with self.captureOnCommitCallbacks(execute=True):
            lead, _ = self.capture()
        self.assertIsNone(lead.owner)
        self.assertTrue(Notification.objects.filter(recipient=self.manager.user, link=lead.get_absolute_url()).exists())

    def test_convert_is_atomic_idempotent_and_keeps_history(self):
        lead, _ = self.capture(company='Karim Traders', budget=D('250000'), details={'size_inch': '75', 'model': 'OH75A'},
                               owner=self.seller)
        activities.plan(lead, 'Call', timezone.now() + timedelta(days=1), assignee=self.seller)
        deal = leads.convert(lead, actor=self.seller.user)
        lead.refresh_from_db()
        self.assertEqual(leads.convert(lead, actor=self.seller.user).pk, deal.pk)
        self.assertEqual(Opportunity.objects.count(), 1)
        self.assertEqual((deal.account.name, deal.contact.phone, deal.amount), ('Karim Traders', '+8801711000001', D('250000')))
        self.assertEqual(deal.followups.count(), 1)
        self.assertIsNotNone(deal.next_followup_at)
        self.assertEqual(lead.status, Lead.CONVERTED)
        second, _ = self.capture(unit=self.hvac, company='Karim Traders')
        self.assertIn(deal.account, leads.matches(second)[0])

    def test_three_unanswered_calls_suggest_closing(self):
        lead, _ = self.capture(owner=self.seller)
        for attempt in range(1, 4):
            _, suggest = activities.log_call(lead, 'no_answer', actor=self.seller.user, employee=self.seller)
            self.assertEqual(suggest, attempt == 3)
            if attempt < 3:
                followup = lead.followups.get(status=FollowUp.OPEN)
                self.assertEqual((timezone.localtime(followup.due_at).date() - timezone.localdate()).days, 2)
        self.assertEqual(lead.status, Lead.NEW)
        activities.log_call(lead, 'connected', actor=self.seller.user, employee=self.seller)
        self.assertEqual((lead.no_answer_count, lead.status), (0, Lead.CONTACTED))

    def test_score_explains_itself(self):
        lead, _ = self.capture(company='X', budget=D('900000'))
        self.assertEqual(lead.score, sum(points for _, points in leads.score_parts(lead)))


class WorkingTimeTests(CRMTestCase):
    def at(self, *parts):
        return timezone.make_aware(datetime(*parts))

    def test_clock_runs_only_in_working_hours(self):
        # 24 December 2026 is a Thursday; Friday is off.
        self.assertEqual(add_working_minutes(self.at(2026, 12, 24, 10, 0), 30), self.at(2026, 12, 24, 10, 30))
        self.assertEqual(add_working_minutes(self.at(2026, 12, 24, 17, 50), 30), self.at(2026, 12, 26, 9, 20))
        self.assertEqual(add_working_minutes(self.at(2026, 12, 25, 12, 0), 30), self.at(2026, 12, 26, 9, 30))
        self.assertEqual(add_working_minutes(self.at(2026, 12, 24, 3, 0), 30), self.at(2026, 12, 24, 9, 30))


class PipelineTests(CRMTestCase):
    def stage(self, name, unit=None):
        return (unit or self.hvac).stages.get(name=name)

    def test_stages_ask_for_what_they_need(self):
        deal = self.deal(owner=self.seller)
        with self.assertRaisesMessage(ValidationError, 'amount'):
            pipeline.move(deal, self.stage('Won'), actor=self.boss)
        deal.amount = 100
        deal.save()
        with self.assertRaisesMessage(ValidationError, 'accepted quotation'):
            pipeline.move(deal, self.stage('Won'), actor=self.boss)
        with self.assertRaisesMessage(ValidationError, 'why'):
            pipeline.move(deal, self.stage('Lost'), actor=self.boss)
        with self.assertRaisesMessage(ValidationError, 'another business unit'):
            pipeline.move(deal, self.stage('Won', self.emart), actor=self.boss)

    def test_reopening_needs_a_manager_and_is_audited(self):
        deal = self.deal(owner=self.seller)
        deal = pipeline.move(deal, self.stage('Lost'), actor=self.seller.user, lost_reason=self.no_response)
        self.assertIsNotNone(deal.closed_at)
        with self.assertRaises(PermissionDenied):
            pipeline.move(deal, self.stage('Contacted'), actor=self.seller.user)
        deal = pipeline.move(deal, self.stage('Contacted'), actor=self.manager.user)
        self.assertIsNone(deal.closed_at)
        self.assertTrue(AuditEvent.objects.filter(object_type='Opportunity', object_id=str(deal.pk), action='updated').exists())

    def test_project_only_once_and_only_after_winning(self):
        kind = ProjectType.objects.create(name='HVAC install')
        deal = self.deal(self.display, owner=self.seller, amount=500)
        with self.assertRaises(ValidationError):
            pipeline.create_project(deal, actor=self.boss, project_type=kind, start_date=timezone.localdate())
        pipeline.move(deal, self.stage('Won', self.display), actor=self.seller.user)
        first = pipeline.create_project(deal, actor=self.boss, project_type=kind, start_date=timezone.localdate())
        second = pipeline.create_project(deal, actor=self.boss, project_type=kind, start_date=timezone.localdate())
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Project.objects.filter(client_name='Lalon University').count(), 1)


class QuotationTests(CRMTestCase):
    def quote(self, *lines, unit=None, owner=None, **extra):
        owner = owner or self.seller
        unit = unit or self.emart
        return quotations.create(self.tenant, unit=unit, account=self.account(owner=owner), actor=owner.user, owner=owner,
                                 subject='LED panels', lines=list(lines) or [self.line()], **extra)

    def test_numbers_run_per_unit_and_year(self):
        year = timezone.localdate().year
        self.assertEqual([self.quote().number, self.quote().number, self.quote(unit=self.hvac).number],
                         [f'EM-{year}-0001', f'EM-{year}-0002', f'HV-{year}-0001'])
        self.assertEqual(next_number(self.other_tenant, 'EM'), f'EM-{year}-0001')

    def test_small_discount_needs_nobody(self):
        quote = quotations.submit(self.quote(self.line(10, 100, 10)), actor=self.seller.user)
        self.assertEqual(quote.status, Quotation.APPROVED)

    def test_large_discount_waits_for_the_manager(self):
        with self.captureOnCommitCallbacks(execute=True):
            quote = quotations.submit(self.quote(self.line(400, 450, 18, 5)), actor=self.seller.user)
        self.assertEqual(quote.status, Quotation.PENDING)
        self.assertTrue(Notification.objects.filter(recipient=self.manager.user, notif_type='crm_quotes').exists())
        with self.assertRaises(ValidationError):
            quotations.mark_sent(quote, actor=self.seller.user)
        with self.assertRaises(PermissionDenied):
            quotations.decide(quote, actor=self.seller.user, approve=True)
        with self.assertRaises(PermissionDenied):
            quotations.decide(quote, actor=self.outsider.user, approve=True)
        quote = quotations.decide(quote, actor=self.manager.user, approve=True)
        self.assertEqual((quote.status, quote.approved_by), (Quotation.APPROVED, self.manager.user))
        self.assertEqual(quote.workflow.current_status, 'approved')

    def test_hidden_discounts_count_too(self):
        product = self.product(price='1000')
        quote = self.quote(self.line(1, 700, product=product))
        self.assertEqual(quotations.largest_discount(quote), D('30.00'))
        quote = self.quote(self.line(1, 100, 100), self.line(100, 1000))
        self.assertTrue(quotations.needs_approval(quote))

    def test_sent_versions_are_frozen(self):
        quote = quotations.submit(self.quote(self.line(1, 100)), actor=self.seller.user)
        quote = quotations.mark_sent(quote, actor=self.seller.user)
        with self.assertRaises(ValidationError):
            quotations.set_lines(quote, [self.line(1, 1)])
        quote = quotations.revise(quote, actor=self.seller.user)
        quotations.set_lines(quote, [self.line(2, 100)])
        quote = quotations.mark_sent(quotations.submit(quote, actor=self.seller.user), actor=self.seller.user)
        old, new = quote.versions.get(version=1), quote.versions.get(version=2)
        self.assertEqual((old.snapshot['grand_total'], new.snapshot['grand_total']), ('100.00', '200.00'))
        self.assertIn(('Total', '100.00', '200.00'), quotations.compare(old.snapshot, new.snapshot))
        with self.assertRaises(RuntimeError):
            old.save()

    def test_expiry_runs_once(self):
        quote = quotations.mark_sent(quotations.submit(self.quote(), actor=self.seller.user), actor=self.seller.user)
        Quotation.objects.filter(pk=quote.pk).update(valid_until=timezone.localdate() - timedelta(days=1))
        self.assertEqual([quotations.expire_due(self.tenant), quotations.expire_due(self.tenant)], [1, 0])

    def test_empty_or_zero_is_refused(self):
        for lines in ([], [self.line(0, 10)]):
            with self.assertRaises(ValidationError):
                quotations.create(self.tenant, unit=self.emart, account=self.account(), actor=self.boss, subject='x', lines=lines)
        self.assertFalse(Quotation.objects.exists())


class ServiceTests(CRMTestCase):
    def contract(self, **extra):
        today = timezone.localdate()
        data = {'start_date': today, 'end_date': today + timedelta(days=364), 'visits_per_year': 4, 'title': 'Chiller AMC',
                'engineer': self.engineer, 'owner': self.seller, **extra}
        return service_desk.create_contract(AMCContract(tenant=self.tenant, unit=self.hvac, account=self.account(), **data),
                                            actor=self.boss)

    def test_visits_are_spread_and_appear_in_the_calendar(self):
        contract = self.contract()
        days = list(contract.visits.values_list('due_date', flat=True))
        self.assertEqual(len(days), 4)
        gaps = {(later - earlier).days for earlier, later in zip(days, days[1:])}
        self.assertEqual(gaps, {73})
        visit = contract.visits.first()
        self.assertEqual(list(visit.schedule_event.assigned_to.all()), [self.engineer.legacy_profile])

    def test_renewal_reminders_come_once_each(self):
        contract = self.contract(start_date=timezone.localdate() - timedelta(days=300), end_date=timezone.localdate() + timedelta(days=60))
        today = timezone.localdate()
        for days, expected in ((0, 1), (1, 0), (30, 1), (31, 0), (53, 1), (60, 0)):
            self.assertEqual(service_desk.renewal_run(self.tenant, today + timedelta(days=days))['alerted'], expected, days)
        self.assertEqual(service_desk.renewal_run(self.tenant, today + timedelta(days=61))['expired'], 1)
        contract.refresh_from_db()
        renewed = service_desk.renew_contract(contract, actor=self.boss)
        self.assertEqual(renewed.start_date, contract.end_date + timedelta(days=1))
        self.assertEqual(service_desk.renew_contract(contract, actor=self.boss).pk, renewed.pk)

    def test_visit_needs_a_report_and_a_real_signature(self):
        visit = self.contract().visits.first()
        for report, name, signature in (('', '', ''), ('ok', '', 'data:image/png;base64,AAAA'), ('ok', 'Mr X', 'data:image/png;base64,AAAA'),
                                        ('ok', 'Mr X', 'data:text/html;base64,AAAA')):
            with self.assertRaises(ValidationError):
                service_desk.complete_visit(visit, actor=self.engineer.user, report=report, signed_by=name, signature=signature)
            visit.refresh_from_db()
        service_desk.complete_visit(visit, actor=self.engineer.user, report='Filters cleaned')
        self.assertEqual(visit.status, 'done')


class VisibilityTests(CRMTestCase):
    def seen(self, employee, model=Lead):
        return set(visible(model, employee.user, self.tenant).values_list('name', flat=True))

    def test_leads_follow_the_data_scope(self):
        for name, owner in (('mine', self.seller), ('hers', self.colleague), ('his', self.outsider), ('nobody', None)):
            Lead.objects.create(tenant=self.tenant, unit=self.hvac, name=name, phone='+8801700000000', owner=owner)
        Lead.objects.create(tenant=self.other_tenant, unit=self.other_tenant.businessunit_related.first(), name='rival')
        self.assertEqual(self.seen(self.seller), {'mine'})
        self.assertEqual(self.seen(self.manager), {'mine', 'hers', 'nobody'})
        self.assertEqual(self.seen(self.engineer), set())
        self.assertEqual(self.seen(self.staff), set())
        self.assertEqual(set(visible(Lead, self.boss, self.tenant).values_list('name', flat=True)), {'mine', 'hers', 'his', 'nobody'})

    def test_account_is_seen_through_its_deal_without_duplicates(self):
        account = self.account(owner=self.colleague)
        self.deal(account=account, owner=self.seller)
        self.deal(account=account, owner=self.seller, name='Second')
        self.assertEqual(visible(type(account), self.seller.user, self.tenant).count(), 1)

    def test_trash_hides_and_restores(self):
        lead = Lead.objects.create(tenant=self.tenant, unit=self.hvac, name='mine', owner=self.seller)
        entry = records.trash(lead, actor=self.seller.user)
        self.assertEqual(self.seen(self.seller), set())
        self.assertEqual(entry.status, TrashEntry.STATUS_ACTIVE)
        records.restore(entry, actor=self.boss)
        self.assertEqual(self.seen(self.seller), {'mine'})
        account = self.account(owner=self.seller)
        self.deal(account=account)
        with self.assertRaises(ValidationError):
            records.trash(account, actor=self.boss)
