"""Changing SECRET_KEY must not lose bank accounts, API keys or encrypted backups."""
import os
from datetime import date
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings

from apps.admin_panel.models import AISetting
from apps.backups import encryption
from apps.backups.models import GoogleDriveConfig
from apps.employees.bank_crypto import decrypt_account_number, encrypt_account_number
from apps.employees.models import Bank, BankBranch, Employee, EmployeeBankAccount
from apps.tenants.management.commands.rotate_secret_key import encrypted_columns

OLD, NEW = 'old-key-for-rotation-tests', 'new-key-for-rotation-tests'
ACCOUNT = '1234567890123'


@override_settings(SECRET_KEY=OLD)
class RotateSecretKeyTests(TestCase):
    def setUp(self):
        self.ai = AISetting.get_settings()
        self.ai.primary_api_key = 'primary-0001'
        self.ai.fallback_configs = [{'provider': 'x', 'api_key': 'fallback-0002', 'label': 'keep me'}]
        self.ai.save()
        self.drive = GoogleDriveConfig.get_config()
        self.drive.service_account_json = '{"k": "drive-0003"}'
        self.drive.master_key_wrapped = encryption.generate_wrapped_key()
        self.drive.save()
        self.sealed = encryption.unwrap_key(self.drive.master_key_wrapped).encrypt(b'old backup')
        bank = Bank.objects.create(name='Rotation Bank', code='ROTB')
        branch = BankBranch.objects.create(bank=bank, name='Main', routing_number='123456789', district='Dhaka')
        employee = Employee.objects.create(employee_number='ROT-1', first_name='R', last_name='T',
                                           joined_date=date(2025, 1, 1))
        self.account = EmployeeBankAccount(employee=employee, bank=bank, branch=branch, account_holder_name='R T')
        self.account.set_account_number(ACCOUNT)
        self.account.save()

    def rotate(self, *args, old=OLD):
        out = StringIO()
        with patch.dict(os.environ, {'OLD_SECRET_KEY': old}):
            call_command('rotate_secret_key', *args, stdout=out)
        return out.getvalue()

    def assert_readable(self):
        self.ai.refresh_from_db(); self.drive.refresh_from_db(); self.account.refresh_from_db()
        self.assertEqual(self.ai.primary_api_key, 'primary-0001')
        self.assertEqual(self.ai.fallback_configs, [{'provider': 'x', 'api_key': 'fallback-0002', 'label': 'keep me'}])
        self.assertIn('drive-0003', self.drive.service_account_json)
        self.assertEqual(self.account.get_account_number(), ACCOUNT)
        self.assertEqual(encryption.unwrap_key(self.drive.master_key_wrapped).decrypt(self.sealed), b'old backup')

    def test_everything_opens_with_the_new_key_and_a_second_run_changes_nothing(self):
        with override_settings(SECRET_KEY=NEW):
            output = self.rotate()
            self.assert_readable()
            for secret in ('0001', '0002', '0003', ACCOUNT, OLD, NEW):
                self.assertNotIn(secret, output)
            self.assertIn('Re-encrypted 0 value(s)', self.rotate())
            self.assert_readable()

    def test_dry_run_changes_nothing(self):
        with override_settings(SECRET_KEY=NEW):
            self.assertIn('Would re-encrypt', self.rotate('--dry-run'))
        self.assert_readable()

    def test_wrong_old_key_changes_nothing(self):
        with override_settings(SECRET_KEY=NEW), self.assertRaisesMessage(CommandError, 'Nothing was changed'):
            self.rotate(old='some-other-key')
        self.assert_readable()

    def test_one_unreadable_value_rolls_everything_back(self):
        with override_settings(SECRET_KEY='third-key'):
            token = encrypt_account_number('999')
        EmployeeBankAccount.objects.filter(pk=self.account.pk).update(account_number_encrypted=token)
        with override_settings(SECRET_KEY=NEW), self.assertRaises(CommandError):
            self.rotate()
        self.ai.refresh_from_db()
        self.assertEqual(self.ai.primary_api_key, 'primary-0001')

    def test_needs_a_different_old_key(self):
        with self.assertRaisesMessage(CommandError, 'equals the current'):
            self.rotate()
        with self.assertRaisesMessage(CommandError, 'Set OLD_SECRET_KEY'):
            self.rotate(old='')

    def test_unreadable_account_number_is_blank_not_ciphertext(self):
        token = encrypt_account_number(ACCOUNT)
        with override_settings(SECRET_KEY=NEW):
            self.assertEqual(decrypt_account_number(token), '')
        self.assertEqual(decrypt_account_number('00112233'), '00112233')

    def test_every_encrypted_looking_column_is_covered(self):
        covered = {f'{model._meta.db_table}.{field.column}' for model, field, _, _ in encrypted_columns()}
        missed = []
        with connection.cursor() as cursor:
            for table in connection.introspection.table_names(cursor):
                for column in connection.introspection.get_table_description(cursor, table):
                    name = f'{table}.{column.name}'
                    if (column.name.endswith(('_encrypted', '_wrapped')) and column.name != 'is_encrypted'  # a yes/no flag
                            and name not in covered):
                        missed.append(name)
        self.assertEqual(missed, [])
