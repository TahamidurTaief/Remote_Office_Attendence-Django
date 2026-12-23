from decimal import Decimal

from django.test import SimpleTestCase, TestCase, override_settings

from apps.tenants import secrets
from apps.tenants.formatting import format_amount, format_money


class MoneyFormattingTests(SimpleTestCase):
    def test_lakh_crore_grouping(self):
        for value, expected in (
            (0, '৳ 0'), (999, '৳ 999'), (1000, '৳ 1,000'), (100000, '৳ 1,00,000'),
            (1245000, '৳ 12,45,000'), (123456789, '৳ 12,34,56,789'),
            (Decimal('-1245000.50'), '-৳ 12,45,000.50'),
        ):
            with self.subTest(value=value):
                self.assertEqual(format_money(value), expected)

    def test_rounding_and_other_groupings(self):
        self.assertEqual(format_amount('2.005'), '2.01')
        self.assertEqual(format_amount(1245000, grouping='thousand'), '1,245,000')
        self.assertEqual(format_amount(1245000, grouping='none'), '1245000')
        self.assertEqual(format_amount(1245000, decimals=2), '12,45,000.00')

    def test_invalid_values_render_empty(self):
        for value in (None, '', 'abc', float('nan'), float('inf')):
            self.assertEqual(format_money(value), '')


class SecretEncryptionTests(SimpleTestCase):
    def test_round_trip_is_not_plain_text(self):
        token = secrets.encrypt_secret('s3cret-ключ-গোপন')
        self.assertTrue(token.startswith(secrets.PREFIX))
        self.assertNotIn('s3cret', token)
        self.assertEqual(secrets.decrypt_secret(token), 's3cret-ключ-গোপন')

    def test_encrypting_twice_is_a_no_op(self):
        token = secrets.encrypt_secret('value')
        self.assertEqual(secrets.encrypt_secret(token), token)

    def test_legacy_plain_text_is_readable(self):
        self.assertEqual(secrets.decrypt_secret('legacy'), 'legacy')

    def test_changed_secret_key_never_leaks_ciphertext(self):
        token = secrets.encrypt_secret('value')
        with override_settings(SECRET_KEY='another-key'):
            with self.assertRaises(secrets.SecretDecryptionError):
                secrets.decrypt_secret(token)
            self.assertEqual(secrets.EncryptedTextField().from_db_value(token, None, None), '')

    def test_mask_reveals_at_most_last_four(self):
        self.assertEqual(secrets.mask_secret(''), '')
        self.assertEqual(secrets.mask_secret('short'), secrets.MASK)
        self.assertEqual(secrets.mask_secret('abcdefghijklmnop'), secrets.MASK + 'mnop')


class CanonicalTenantTests(TestCase):
    def setUp(self):
        from types import SimpleNamespace
        from django.contrib.auth import get_user_model
        from apps.tenants.models import Tenant
        Tenant.objects.exclude(slug='signtech').update(status='inactive')
        self.tenant, _ = Tenant.objects.get_or_create(slug='signtech', defaults={'name': 'Signtech'})
        self.user = get_user_model().objects.create_user(email='m@example.com', password='x-Unit-7788', role='admin')
        self.request = SimpleNamespace(user=self.user)

    def resolve(self):
        from apps.tenants.services import CompanyConfigurationService
        return CompanyConfigurationService.get_canonical_tenant(self.request)

    def test_single_company_is_used_when_no_membership_was_recorded(self):
        self.assertEqual(self.resolve(), self.tenant)

    def test_deactivated_membership_fails_closed(self):
        from apps.tenants.models import TenantMembership
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=False)
        self.assertIsNone(self.resolve())

    def test_several_companies_fail_closed(self):
        from apps.tenants.models import Tenant
        Tenant.objects.create(name='Other', slug='other-co', status='active')
        self.assertIsNone(self.resolve())
