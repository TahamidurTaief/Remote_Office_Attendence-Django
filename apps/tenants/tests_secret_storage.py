"""Secrets are encrypted in the database and never rendered back to a browser."""
import importlib
import json

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from apps.admin_panel.models import AISetting
from apps.backups.models import GoogleDriveConfig
from apps.payroll.models import SalaryComponent
from apps.tenants.models import CompanyConfiguration, Tenant


def raw(table, column, pk):
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT {column} FROM {table} WHERE id = %s', [pk])
        return str(cursor.fetchone()[0])


class SecretStorageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(email='root@example.com', password='x-Unit-7788')

    def setUp(self):
        self.client.force_login(self.admin)
        self.ai = AISetting.get_settings()
        self.ai.primary_api_key = 'primary-key-0001'
        self.ai.fallback_configs = [
            {'provider': 'groq', 'model': 'm1', 'api_key': 'groq-key-0002', 'label': "O'Neil \"A\"", 'is_active': True},
            {'provider': 'openai', 'model': 'm2', 'api_key': 'openai-key-0003', 'label': 'B', 'is_active': False},
        ]
        self.ai.save()

    def test_database_never_holds_plain_secrets(self):
        tenant = Tenant.objects.create(name='Sec', slug='sec-tenant')
        company = CompanyConfiguration.objects.create(tenant=tenant, api_secret='company-secret-0004')
        drive = GoogleDriveConfig.get_config()
        drive.service_account_json = '{"private_key": "drive-key-0005"}'
        drive.save()
        stored = ' '.join([
            raw('admin_panel_aisetting', 'primary_api_key', self.ai.pk),
            raw('admin_panel_aisetting', 'fallback_configs', self.ai.pk),
            raw('tenants_companyconfiguration', 'api_secret', company.pk),
            raw('backups_googledriveconfig', 'service_account_json', drive.pk),
        ])
        for secret in ('key-0001', 'key-0002', 'key-0003', 'secret-0004', 'key-0005'):
            self.assertNotIn(secret, stored)
        company.refresh_from_db(); drive.refresh_from_db(); self.ai.refresh_from_db()
        self.assertEqual(company.api_secret, 'company-secret-0004')
        self.assertIn('drive-key-0005', drive.service_account_json)
        self.assertEqual(self.ai.fallback_configs[1]['api_key'], 'openai-key-0003')

    def test_migration_encrypts_existing_rows_and_is_reversible(self):
        migration = importlib.import_module('apps.admin_panel.migrations.0002_encrypt_secrets')
        editor = type('Editor', (), {'connection': connection, 'quote_name': staticmethod(connection.ops.quote_name)})()
        migration.decrypt_existing(django_apps, editor)
        self.assertEqual(raw('admin_panel_aisetting', 'primary_api_key', self.ai.pk), 'primary-key-0001')
        self.assertIn('groq-key-0002', raw('admin_panel_aisetting', 'fallback_configs', self.ai.pk))
        migration.encrypt_existing(django_apps, editor)
        self.assertNotIn('primary-key-0001', raw('admin_panel_aisetting', 'primary_api_key', self.ai.pk))
        self.assertNotIn('groq-key-0002', raw('admin_panel_aisetting', 'fallback_configs', self.ai.pk))
        self.ai.refresh_from_db()
        self.assertEqual(self.ai.primary_api_key, 'primary-key-0001')

    def test_ai_settings_page_contains_no_key(self):
        html = self.client.get(reverse('admin_panel:ai_settings')).content.decode()
        for secret in ('primary-key-0001', 'groq-key-0002', 'openai-key-0003'):
            self.assertNotIn(secret, html)
        self.assertIn('key_ref', html)

    def test_ai_settings_page_requires_settings_permission(self):
        from apps.accounts.models import UserPermissionOverride
        from apps.accounts.rbac_registry import RBACRegistryService
        viewer = get_user_model().objects.create_user(email='viewer@example.com', password='x-Unit-7788', role='manager')
        UserPermissionOverride.objects.create(
            user=viewer, permission=RBACRegistryService.ensure_permission('dashboard.view'), is_granted=True, data_scope='company')
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(reverse('admin_panel:ai_assistant')).status_code, 200)
        self.assertEqual(self.client.get(reverse('admin_panel:ai_settings')).status_code, 403)

    def save_fallbacks(self, rows):
        self.client.post(reverse('admin_panel:ai_settings_save'), {'fallback_configs_json': json.dumps(rows)})
        self.ai.refresh_from_db()
        return self.ai.fallback_configs

    def test_removing_an_entry_keeps_each_key_with_its_provider(self):
        saved = self.save_fallbacks([{'provider': 'openai', 'model': 'm2', 'label': 'B', 'api_key': '', 'key_ref': 1}])
        self.assertEqual([(f['provider'], f['api_key']) for f in saved], [('openai', 'openai-key-0003')])

    def test_a_stored_key_cannot_be_moved_to_another_provider(self):
        saved = self.save_fallbacks([{'provider': 'gemini', 'api_key': '', 'key_ref': 1}, {'provider': 'groq', 'key_ref': 99}])
        self.assertEqual([f['api_key'] for f in saved], ['', ''])

    def test_drive_key_is_not_rendered_and_blank_keeps_it(self):
        drive = GoogleDriveConfig.get_config()
        drive.service_account_json = '{"private_key": "drive-key-0005"}'
        drive.save()
        self.assertNotIn('drive-key-0005', self.client.get(reverse('backups:backup_list')).content.decode())
        self.client.post(reverse('backups:save_drive_config'), {'service_account_json': '', 'folder_id': 'abc'})
        drive.refresh_from_db()
        self.assertIn('drive-key-0005', drive.service_account_json)
        self.client.post(reverse('backups:save_drive_config'), {'remove_service_account': 'on'})
        drive.refresh_from_db()
        self.assertEqual(drive.service_account_json, '')

    def test_salary_form_json_is_escaped_inside_its_attribute(self):
        SalaryComponent.objects.create(name='Bonus "><script>alert(1)</script>', code='XSSBONUS', type='earning')
        html = self.client.get(reverse('payroll:salary_structure_create')).content.decode()
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertIn('availableComponents: [{&quot;', html)


class SettingsPermissionTests(TestCase):
    def test_settings_permissions_exist_and_admins_hold_them(self):
        from apps.accounts.models import RolePermission
        from apps.accounts.rbac_registry import RBACRegistryService
        RBACRegistryService.sync_database()
        for codename in ('settings.view', 'settings.edit'):
            self.assertTrue(RolePermission.objects.filter(role__code='admin', permission__codename=codename).exists(), codename)
            self.assertFalse(RolePermission.objects.filter(role__code='staff', permission__codename=codename).exists(), codename)
