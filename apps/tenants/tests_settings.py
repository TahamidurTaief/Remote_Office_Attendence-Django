"""Settings are used, validated, permission-checked, audited and never leak secrets."""
import re
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role, UserPreference, UserRoleAssignment
from apps.audit.models import AuditEvent
from apps.tenants.app_settings import SECTIONS, company_profile, get_setting, save_section, section_values
from apps.tenants.models import CompanyConfiguration, Tenant, TenantSetting

User = get_user_model()


class EverySettingIsUsedTests(SimpleTestCase):
    def test_no_field_without_a_reader(self):
        source = ''
        for path in Path(settings.BASE_DIR, 'apps').rglob('*.py'):
            if path.name != 'app_settings.py' and 'test' not in path.name and 'migrations' not in path.parts:
                source += path.read_text(encoding='utf-8')
        unused = [f'{section.key}.{key}' for section in SECTIONS.values() for key in section.fields
                  if not re.search(rf"""['"]({re.escape(section.key)}\.)?{re.escape(key)}['"]""", source)]
        self.assertEqual(unused, [])


class SettingsPagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)
        cls.tenant = Tenant.objects.filter(slug__isnull=False).first() or Tenant.objects.create(name='Co', slug='co')
        cls.admin = User.objects.create_superuser(email='owner@example.test', password='Owner-pass-1')
        cls.staff = User.objects.create_user(email='staff@example.test', password='Staff-pass-1', role='staff')
        cls.hr = User.objects.create_user(email='hr@example.test', password='Hr-pass-1', role='admin')
        UserRoleAssignment.objects.get_or_create(user=cls.hr, role=Role.objects.get(code='hr'))

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.force_login(self.admin)

    def pages(self):
        return [reverse(f'settings:{name}') for name in ('home', 'company', 'security', 'notifications')]

    def test_admin_opens_every_page(self):
        for url in [*self.pages(), reverse('settings:personal')]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_staff_open_only_their_own_preferences(self):
        self.client.force_login(self.staff)
        for url in self.pages():
            self.assertEqual(self.client.get(url).status_code, 403, url)
            self.assertEqual(self.client.post(url, {}).status_code, 403 if url != reverse('settings:home') else 403, url)
        self.assertEqual(self.client.get(reverse('settings:personal')).status_code, 200)

    def test_old_address_redirects(self):
        self.assertRedirects(self.client.get('/tenants/settings/company/'), reverse('settings:company'))

    def section_data(self, key, **changes):
        data = {name: 'on' if value is True else value for name, value in section_values(key, self.tenant).items() if value is not False}
        return {**data, **changes}

    def test_secret_is_encrypted_hidden_and_not_audited(self):
        url = reverse('settings:notifications')
        response = self.client.post(url, self.section_data(
            'notifications', smtp_host='smtp.example.test', smtp_password='s3cret-Value-99'), follow=True)
        self.assertContains(response, 'Saved')
        self.assertNotContains(response, 's3cret-Value-99')
        self.assertEqual(get_setting('notifications.smtp_password', self.tenant), 's3cret-Value-99')
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute('SELECT "values", secrets FROM tenants_tenantsetting')
            self.assertNotIn('s3cret-Value-99', str(cursor.fetchall()))
        for log in AuditEvent.objects.all():
            self.assertNotIn('s3cret-Value-99', str(log.__dict__))
        # A blank password keeps the stored one.
        self.client.post(url, self.section_data('notifications', smtp_host='smtp2.example.test', smtp_password=''))
        self.assertEqual(get_setting('notifications.smtp_password', self.tenant), 's3cret-Value-99')
        self.assertEqual(get_setting('notifications.smtp_host', self.tenant), 'smtp2.example.test')

    def test_invalid_values_save_nothing(self):
        response = self.client.post(reverse('settings:security'), self.section_data('security', login_lock_after='99'))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, 'must be between 3 and 20', status_code=422)
        self.assertFalse(TenantSetting.objects.filter(section='security').exists())

    def test_admin_cannot_lock_themselves_out_of_the_network(self):
        response = self.client.post(reverse('settings:security'), self.section_data('security', admin_networks='10.9.0.0/16'))
        self.assertContains(response, 'lock you out', status_code=422)

    def test_office_network_limits_the_admin_area_only(self):
        save_section('security', self.section_data('security', admin_networks='10.9.0.0/16'), user=self.admin, tenant=self.tenant)
        self.assertEqual(self.client.get(reverse('settings:company')).status_code, 403)
        self.assertNotEqual(self.client.get(reverse('settings:personal')).status_code, 403)

    def test_session_ends_after_the_absolute_limit(self):
        self.client.get(reverse('settings:personal'))
        session = self.client.session
        session['signed_in_at'] = int(timezone.now().timestamp()) - 31 * 86400
        session.save()
        response = self.client.get(reverse('settings:personal'))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_password_rules_follow_the_setting(self):
        save_section('security', self.section_data('security', password_min_length='12', password_require_mixed='on'),
                     user=self.admin, tenant=self.tenant)
        with self.assertRaises(ValidationError):
            validate_password('Zebra-pie-7')
        with self.assertRaises(ValidationError):
            validate_password('zebra-piano-window')
        validate_password('zebra-piano-window-7')

    def company_data(self, **changes):
        return {'company_name': 'Signtech', 'date_format': 'YYYY-MM-DD', 'time_format': '24h', 'currency': 'BDT',
                'digit_grouping': 'western', 'week_start': '6', **changes}

    def test_company_profile_changes_dates_and_money_everywhere(self):
        from apps.accounts.templatetags.ui_tags import ft_date, money
        self.assertEqual(money(1245000), '\u09f3 12,45,000')
        response = self.client.post(reverse('settings:company'), self.company_data())
        self.assertRedirects(response, reverse('settings:company'))
        self.assertEqual(company_profile(self.tenant)['name'], 'Signtech')
        self.assertEqual(money(1245000), '\u09f3 1,245,000')
        self.assertEqual(ft_date(timezone.datetime(2026, 12, 5).date()), '2026-12-05')
        self.assertTrue(AuditEvent.objects.filter(module='settings').exists())

    def test_logo_must_be_an_image(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        response = self.client.post(reverse('settings:company'), self.company_data(
            logo=SimpleUploadedFile('logo.png', b'<svg onload=alert(1)>', content_type='image/png')))
        self.assertEqual(response.status_code, 422)
        self.assertFalse(CompanyConfiguration.objects.exclude(logo='').exclude(logo=None).exists())

    def test_test_email_goes_only_to_the_signed_in_admin(self):
        self.client.post(reverse('settings:test_email'), {'to': 'someone@else.test'})
        self.assertEqual([message.to for message in mail.outbox], [['owner@example.test']])
        with patch('django.core.mail.EmailMessage.send', side_effect=OSError('secret host detail')):
            response = self.client.post(reverse('settings:test_email'), follow=True)
        self.assertContains(response, 'did not accept the test')
        self.assertNotContains(response, 'secret host detail')

    def test_personal_choices_mute_only_the_unticked_groups(self):
        self.client.force_login(self.staff)
        self.client.post(reverse('settings:personal'), {'notify': ['crm_leads']})
        self.assertEqual(UserPreference.muted_user_ids('crm_leads', [self.staff.pk]), set())
        self.assertEqual(UserPreference.muted_user_ids('crm_digest', [self.staff.pk, self.admin.pk]), {self.staff.pk})

    def test_every_field_is_saved_and_audited(self):
        samples = {'text': 'New text', 'textarea': 'New text', 'email': 'new@example.test', 'time': '10:30', 'secret': 'New-secret-1', 'networks': '127.0.0.0/8'}
        for section in SECTIONS.values():
            for item in section.fields.values():
                with self.subTest(section=section.key, field=item.key):
                    now = section_values(section.key, self.tenant)[item.key]
                    if item.kind == 'bool':
                        new = not now
                    elif item.kind == 'int':
                        new = item.min if now != item.min else item.min + 1
                    elif item.kind == 'choice':
                        new = next(value for value, _ in item.choices if value != now)
                    elif item.kind == 'multi':
                        new = [item.choices[0][0]]
                    else:
                        new = '19:30' if item.key == 'work_end' else samples[item.kind]
                    events = AuditEvent.objects.count()
                    data = self.section_data(section.key, **{item.key: 'on' if new is True else new})
                    if new is False:
                        del data[item.key]
                    self.assertRedirects(self.client.post(reverse(f'settings:{section.key}'), data), reverse(f'settings:{section.key}'), fetch_redirect_response=False)
                    self.assertEqual(get_setting(f'{section.key}.{item.key}', self.tenant), new)
                    cache.clear()
                    self.assertEqual(get_setting(f'{section.key}.{item.key}', self.tenant), new)
                    self.assertGreater(AuditEvent.objects.count(), events)
