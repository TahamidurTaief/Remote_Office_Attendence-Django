from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import Role, UserRoleAssignment
from apps.branches.models import Branch
from apps.crm.defaults import ensure_defaults
from apps.crm.models import Account, BusinessUnit, LeadSource, LostReason, Opportunity, Product, ProductPrice, UnitMember
from apps.employees.models import Employee, EmployeeProfile
from apps.tenants.context import get_default_tenant
from apps.tenants.models import Tenant, TenantMembership

User = get_user_model()


class CRMTestCase(TestCase):
    """One company with a sales team, a service engineer and people without CRM access, plus a second company."""

    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)
        cls.tenant = get_default_tenant() or Tenant.objects.create(name='Signtech', slug='signtech')
        cls.other_tenant = Tenant.objects.create(name='Rival', slug='rival')
        ensure_defaults(cls.tenant)
        ensure_defaults(cls.other_tenant)
        cls.hvac, cls.display, cls.emart, cls.electronics = (
            BusinessUnit.objects.get(tenant=cls.tenant, code=code) for code in ('hvac', 'display', 'emart', 'electronics'))
        cls.dhaka = Branch.objects.create(name='Dhaka', latitude=23.8, longitude=90.4, radius_meters=200)
        cls.ctg = Branch.objects.create(name='Chittagong', latitude=22.3, longitude=91.8, radius_meters=200)
        cls.boss = User.objects.create_superuser(email='boss@example.test', password='x')
        cls.manager = cls.person('Mita', 'sales_manager', cls.dhaka)
        cls.seller = cls.person('Sumon', 'sales_executive', cls.dhaka, cls.manager)
        cls.colleague = cls.person('Rina', 'sales_executive', cls.ctg, cls.manager)
        cls.outsider = cls.person('Omar', 'sales_executive', cls.ctg)
        cls.engineer = cls.person('Eshan', 'service_engineer', cls.dhaka)
        cls.staff = cls.person('Staff', 'staff', cls.dhaka)
        cls.website = LeadSource.objects.get(tenant=cls.tenant, code='website')
        cls.no_response = LostReason.objects.get(tenant=cls.tenant, name='No response')

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    @classmethod
    def person(cls, name, role, branch, manager=None):
        user = User.objects.create_user(email=f'{name.lower()}@example.test', password='x', role='staff')
        employee = Employee.objects.create(employee_number=f'E-{name}', first_name=name, last_name='Test', user=user, branch=branch,
                                           reporting_manager=manager, status='active')
        profile = EmployeeProfile.objects.filter(user=user).first() or EmployeeProfile(user=user)
        profile.employee_id, profile.full_name, profile.branch = f'P-{name}', f'{name} Test', branch
        profile.phone, profile.joined_date, profile.master_employee = f'0170000{employee.pk:04d}', timezone.localdate(), employee
        profile.is_active = True
        profile.save()
        user.role_assignments.all().delete()
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code=role))
        TenantMembership.objects.get_or_create(tenant=cls.tenant, user=user)
        return Employee.objects.get(pk=employee.pk)

    def member(self, unit, employee, cities=''):
        return UnitMember.objects.create(tenant=self.tenant, unit=unit, employee=employee, cities=cities)

    def account(self, name='Lalon University', owner=None, tenant=None):
        return Account.objects.create(tenant=tenant or self.tenant, name=name, owner=owner)

    def deal(self, unit=None, owner=None, stage=None, amount=0, account=None, name='Chiller'):
        unit = unit or self.hvac
        stage = stage or unit.stages.first()
        return Opportunity.objects.create(tenant=unit.tenant, unit=unit, stage=stage, probability=stage.probability, name=name,
                                          account=account or self.account(owner=owner), owner=owner, amount=amount)

    def product(self, unit=None, sku='LED-18', price='450', **extra):
        unit = unit or self.emart
        product = Product.objects.create(tenant=unit.tenant, unit=unit, sku=sku, name=f'{sku} panel', **extra)
        if price is not None:
            ProductPrice.objects.create(tenant=unit.tenant, product=product, price=Decimal(price),
                                        valid_from=timezone.localdate() - timedelta(days=30))
        return product

    @staticmethod
    def line(quantity=1, price=100, discount=0, tax=0, description='Item', product=None):
        return {'product_id': product.pk if product else None, 'description': description, 'details': '',
                'quantity': Decimal(str(quantity)), 'unit_label': 'pcs', 'unit_price': Decimal(str(price)),
                'discount_percent': Decimal(str(discount)), 'tax_percent': Decimal(str(tax))}
