"""Re-encrypt stored secrets after SECRET_KEY changes.

Bank account and mobile wallet numbers, API keys, SMTP and inbound API secrets and the backup key are encrypted with keys derived from
SECRET_KEY. Start the app with the new SECRET_KEY, pass the previous one in OLD_SECRET_KEY, and run this once:

    OLD_SECRET_KEY='<previous>' python manage.py rotate_secret_key --dry-run
    OLD_SECRET_KEY='<previous>' python manage.py rotate_secret_key

Everything changes in one transaction or nothing does. Running it again is harmless. No value is ever printed.
"""
import base64
import json
import os

from cryptography.fernet import InvalidToken
from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from apps.backups import encryption as backup_crypto
from apps.employees import bank_crypto
from apps.tenants import secrets as app_secrets


class Unreadable(Exception):
    """Neither the old nor the new key opens the value."""


def _recrypt(token: bytes, old, new):
    """New token, or None when the value already uses the new key."""
    try:
        new.decrypt(token)
        return None
    except InvalidToken:
        pass
    try:
        return new.encrypt(old.decrypt(token))
    except InvalidToken as exc:
        raise Unreadable from exc


def _app_secret(value, old, new):
    if not app_secrets.is_encrypted(value):
        return None  # empty, or written before encryption existed
    token = _recrypt(value[len(app_secrets.PREFIX):].encode('ascii'), old, new)
    return token and app_secrets.PREFIX + token.decode('ascii')


def _api_keys_json(value, old, new):
    data = json.loads(value) if isinstance(value, str) else value
    changed = []

    def swap(item):
        token = _app_secret(item, old, new)
        if token:
            changed.append(token)
        return token or item

    result = app_secrets._map_api_keys(data, swap)
    return json.dumps(result) if changed else None


def _bank(value, old, new):
    if not value.startswith('gAAAA'):
        return None
    token = _recrypt(value.encode('ascii'), old, new)
    return token and token.decode('ascii')


def _backup_key(value, old, new):
    token = _recrypt(base64.b64decode(value.encode('ascii')), old, new)
    return token and base64.b64encode(token).decode('ascii')


def encrypted_columns():
    """(model, field, converter, key factory) for every column encrypted with a SECRET_KEY-derived key."""
    found = []
    for model in apps.get_models():
        if model._meta.proxy or not model._meta.managed:
            continue
        for field in model._meta.local_fields:
            if isinstance(field, app_secrets.EncryptedTextField):
                found.append((model, field, _app_secret, app_secrets._fernet_for))
            elif isinstance(field, app_secrets.ApiKeyJSONField):
                found.append((model, field, _api_keys_json, app_secrets._fernet_for))
            elif field.name in ('account_number_encrypted', 'wallet_number_encrypted'):
                found.append((model, field, _bank, bank_crypto.fernet_for))
            elif field.name == 'master_key_wrapped':
                found.append((model, field, _backup_key, backup_crypto.fernet_for))
    return found


class Command(BaseCommand):
    help = 'Re-encrypt stored secrets from OLD_SECRET_KEY to the current SECRET_KEY.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Check every value without changing anything.')

    def handle(self, *args, dry_run=False, **options):
        previous = os.getenv('OLD_SECRET_KEY', '')
        if not previous:
            raise CommandError('Set OLD_SECRET_KEY to the previous SECRET_KEY.')
        if previous == settings.SECRET_KEY:
            raise CommandError('OLD_SECRET_KEY equals the current SECRET_KEY. Start with the new SECRET_KEY first.')

        problems, total = [], 0
        quote = connection.ops.quote_name
        with transaction.atomic():
            for model, field, convert, key_for in encrypted_columns():
                old, new = key_for(previous), key_for(str(settings.SECRET_KEY))
                table, column, pk = quote(model._meta.db_table), quote(field.column), quote(model._meta.pk.column)
                cast = '::jsonb' if connection.vendor == 'postgresql' and convert is _api_keys_json else ''
                changed = kept = 0
                with connection.cursor() as cursor:
                    cursor.execute(f'SELECT {pk}, {column} FROM {table} WHERE {column} IS NOT NULL')
                    for row_id, value in cursor.fetchall():
                        if not value:
                            continue
                        try:
                            token = convert(value, old, new)
                        except (Unreadable, ValueError):
                            problems.append(f'{model._meta.label}.{field.name} id={row_id}')
                            continue
                        if token is None:
                            kept += 1
                            continue
                        cursor.execute(f'UPDATE {table} SET {column} = %s{cast} WHERE {pk} = %s', [token, row_id])
                        changed += 1
                total += changed
                self.stdout.write(f'{model._meta.label}.{field.name}: {changed} re-encrypted, {kept} unchanged')
            if problems:
                transaction.set_rollback(True)
            elif dry_run:
                transaction.set_rollback(True)
        if problems:
            raise CommandError(
                'Nothing was changed. These values open with neither key; clear or re-enter them, then run again:\n  '
                + '\n  '.join(problems))
        self.stdout.write(self.style.SUCCESS(f'{"Would re-encrypt" if dry_run else "Re-encrypted"} {total} value(s).'))
