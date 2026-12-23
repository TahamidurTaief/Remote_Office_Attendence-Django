import random
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.crm.defaults import ensure_defaults
from apps.crm.models import (
    AMCContract, Account, BusinessUnit, Contact, ContactPhone, FollowUp, Lead, LeadSource, LostReason, Opportunity, Product, ProductPrice,
    Quotation, ServiceTicket,
)
from apps.crm.services import activities, leads, quotations, service_desk
from apps.employees.models import Employee
from apps.tenants.context import get_default_tenant

MARK = 'crm-demo'
PEOPLE = ('Karim Hossain', 'Nusrat Jahan', 'Tanvir Ahmed', 'রাশেদ খান', 'Farhana Akter', 'Imran Kabir', 'সাদিয়া ইসলাম', 'Mahmud Hasan', 'Rezaul Karim', 'Tania Sultana')
COMPANIES = ('Padma Textiles', 'Green Leaf Hospital', 'Meghna University', 'Cafe Rio', 'Bay View Hotel', 'Star Pharma', 'Jamuna Foods', 'আলোক স্কুল')
NEEDS = {'hvac': 'Central AC for a new floor', 'display': 'Outdoor display for the front wall', 'emart': 'LED panels for an office', 'electronics': 'Smart switches for a flat'}


class Command(BaseCommand):
    help = 'Fill an empty test system with invented CRM records. --clear removes them again. Never needed in production.'

    def add_arguments(self, parser):
        parser.add_argument('--leads', type=int, default=40, help='How many leads (default 40). Above 200 they are written in bulk, for load tests.')
        parser.add_argument('--clear', action='store_true', help='Delete the demo records and stop.')

    def handle(self, *args, leads, clear, **options):
        tenant = get_default_tenant()
        if tenant is None:
            raise CommandError('Run bootstrap_tenant first.')
        if clear:
            return self.clear(tenant)
        if Account.objects.filter(tenant=tenant, notes=MARK).exists():
            raise CommandError('Demo records are already there. Use --clear to remove them.')
        ensure_defaults(tenant)
        actor = get_user_model().objects.filter(is_superuser=True, is_active=True).first()
        if actor is None:
            raise CommandError('Create an administrator first.')
        with transaction.atomic():
            self.fill(tenant, actor, min(leads, 200))
            if leads > 200:
                self.bulk(tenant, leads - 200)
        self.stdout.write(self.style.SUCCESS(f'{leads} demo leads with customers, deals, quotations and contracts were added.'))

    def clear(self, tenant):
        with transaction.atomic():
            accounts = Account.objects.filter(tenant=tenant, notes=MARK)
            Quotation.objects.filter(account__in=accounts).delete()
            ServiceTicket.objects.filter(account__in=accounts).delete()
            AMCContract.objects.filter(account__in=accounts).delete()
            Opportunity.objects.filter(account__in=accounts).delete()
            Contact.objects.filter(account__in=accounts).delete()
            count = Lead.objects.filter(tenant=tenant, utm__utm_campaign=MARK).delete()[0]
            accounts.delete()
            ProductPrice.objects.filter(product__tenant=tenant, product__description=MARK).delete()
            Product.objects.filter(tenant=tenant, description=MARK).delete()
        self.stdout.write(f'Demo records removed ({count} lead rows).')

    def fill(self, tenant, actor, amount):
        rng, now, today = random.Random(7), timezone.now(), timezone.localdate()
        units = list(BusinessUnit.objects.filter(tenant=tenant, is_active=True).prefetch_related('stages'))
        sources = list(LeadSource.objects.filter(tenant=tenant, is_active=True))
        reasons = list(LostReason.objects.filter(tenant=tenant, is_active=True))
        staff = list(Employee.objects.filter(is_trashed=False, status='active', user__is_active=True)[:4])
        products = []
        for sku, unit_code, price in (('OH75A-DEMO', 'display', None), ('LED-18-DEMO', 'emart', 450), ('VRF-10-DEMO', 'hvac', 850000), ('SW-1-DEMO', 'electronics', 1200)):
            unit = next((item for item in units if item.code == unit_code), None)
            if unit:
                product = Product.objects.create(tenant=tenant, unit=unit, sku=sku, name=f'Demo product {sku}', description=MARK)
                if price:
                    ProductPrice.objects.create(tenant=tenant, product=product, price=price, valid_from=today - timedelta(days=60))
                products.append(product)
        accounts = []
        for index, name in enumerate(COMPANIES):
            account = Account.objects.create(tenant=tenant, name=name, notes=MARK, city=rng.choice(('Dhaka', 'Chittagong')), phone=f'+88017000001{index:02d}',
                                             owner=rng.choice(staff) if staff else None, created_by=actor)
            contact = Contact.objects.create(tenant=tenant, account=account, name=PEOPLE[index], designation='Manager', created_by=actor)
            ContactPhone.objects.create(tenant=tenant, contact=contact, number=account.phone, is_primary=True)
            accounts.append((account, contact))
        for index in range(amount):
            unit = rng.choice(units)
            lead, _ = leads.capture(tenant, unit, actor=actor, owner=rng.choice(staff) if staff and index % 5 else None, assign_now=False, name=rng.choice(PEOPLE),
                                    company=rng.choice(('', *COMPANIES)), phone=f'+8801790{index:06d}', source=rng.choice(sources), requirement=NEEDS.get(unit.code, 'Please call'),
                                    budget=Decimal(rng.randrange(20, 4000) * 1000) if index % 2 else None, utm={'utm_campaign': MARK})
            if index % 3 == 0:
                activities.log_call(lead, rng.choice(('connected', 'no_answer')), actor=actor, employee=lead.owner)
            if index % 9 == 4:
                leads.close_lost(lead, rng.choice(reasons), actor=actor)
            Lead.objects.filter(pk=lead.pk).update(created_at=now - timedelta(days=rng.randrange(0, 60), hours=rng.randrange(24)))
        for index in range(max(8, amount // 2)):
            unit, (account, contact) = rng.choice(units), rng.choice(accounts)
            stage = rng.choice(list(unit.stages.all()))
            deal = Opportunity.objects.create(
                tenant=tenant, unit=unit, stage=stage, probability=stage.probability, name=f'{NEEDS.get(unit.code, "Order")} {index + 1}', account=account, contact=contact,
                owner=account.owner, amount=rng.randrange(20, 4000) * 1000, source=rng.choice(sources), expected_close=today + timedelta(days=rng.randrange(-10, 70)),
                created_by=actor, stage_changed_at=now - timedelta(days=rng.randrange(0, 25)), closed_at=now if stage.is_closed else None,
                lost_reason=rng.choice(reasons) if stage.is_lost else None)
            if index % 2:
                quote = quotations.create(tenant, unit=unit, account=account, contact=contact, opportunity=deal, actor=actor, owner=account.owner, subject=deal.name, lines=[{
                    'product_id': None, 'description': NEEDS.get(unit.code, 'Goods'), 'details': '', 'quantity': Decimal(rng.randrange(1, 9)), 'unit_label': 'pcs',
                    'unit_price': Decimal(rng.randrange(1, 900) * 1000), 'discount_percent': Decimal(rng.choice((0, 5, 18))), 'tax_percent': Decimal(rng.choice((0, 5)))}])
                if index % 4 == 1 and quotations.submit(quote, actor=actor).status == Quotation.APPROVED:
                    quotations.mark_sent(quote, actor=actor)
            elif not stage.is_closed:
                activities.plan(deal, 'Call about the offer', now + timedelta(hours=rng.randrange(-30, 90)), assignee=account.owner, actor=actor)
        for index, (account, _) in enumerate(accounts[:4]):
            start = today - timedelta(days=(330, 200, 30, 0)[index])
            contract = service_desk.create_contract(AMCContract(
                tenant=tenant, unit=units[0], account=account, title='AC care', start_date=start, end_date=start + timedelta(days=364), value=60000 + index * 15000,
                owner=account.owner, engineer=account.owner), actor=actor)
            service_desk.open_ticket(ServiceTicket(tenant=tenant, account=account, contract=contract, title='Indoor unit drips', engineer=account.owner), actor=actor)

    def bulk(self, tenant, amount):
        """Plain rows without timeline, only to measure pages with a lot of data."""
        rng, now = random.Random(11), timezone.now()
        units, staff = list(BusinessUnit.objects.filter(tenant=tenant)), [*Employee.objects.filter(is_trashed=False)[:50], None]
        sources = list(LeadSource.objects.filter(tenant=tenant))
        Account.objects.bulk_create([Account(tenant=tenant, name=f'Demo customer {index:05d}', notes=MARK, phone=f'+8801780{index:06d}', owner=rng.choice(staff))
                                     for index in range(amount // 4)], batch_size=500)
        accounts = list(Account.objects.filter(tenant=tenant, notes=MARK).values_list('pk', flat=True))
        rows = [Lead(tenant=tenant, unit=rng.choice(units), name=f'{rng.choice(PEOPLE)} {index}', phone=f'+8801770{index:06d}', source=rng.choice(sources), owner=rng.choice(staff),
                     status=rng.choice((Lead.NEW, Lead.CONTACTED, Lead.QUALIFIED, Lead.LOST)), score=rng.randrange(100), requirement='Load test', utm={'utm_campaign': MARK},
                     last_activity_at=now - timedelta(days=rng.randrange(90))) for index in range(amount)]
        Lead.objects.bulk_create(rows, batch_size=500)
        stages = {unit.pk: list(unit.stages.all()) for unit in units}
        deals = []
        for index in range(amount // 5):
            unit = rng.choice(units)
            stage = rng.choice(stages[unit.pk])
            deals.append(Opportunity(tenant=tenant, unit=unit, stage=stage, probability=stage.probability, name=f'Demo deal {index}', account_id=rng.choice(accounts), owner=rng.choice(staff),
                                     amount=rng.randrange(5000) * 1000, closed_at=now - timedelta(days=rng.randrange(300)) if stage.is_closed else None))
        Opportunity.objects.bulk_create(deals, batch_size=500)
        mine = list(Lead.objects.filter(tenant=tenant, utm__utm_campaign=MARK, owner__isnull=False, status=Lead.NEW)[:amount // 4])
        FollowUp.objects.bulk_create([FollowUp(tenant=tenant, title='Call', lead=lead, assignee_id=lead.owner_id, due_at=now + timedelta(hours=rng.randrange(-200, 400))) for lead in mine], batch_size=500)
