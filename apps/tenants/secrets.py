"""Encryption at rest for application secrets (API keys, SMTP password, ...).

Values are stored as ``enc:v1:<fernet token>``. The key is derived from
``SECRET_KEY`` exactly like the bank-account and backup helpers, with its own
salt, so a database dump alone never reveals a secret. Rows written before
encryption was introduced have no prefix and are still readable.
"""
import base64
import hashlib
import json
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import models

PREFIX = 'enc:v1:'
MASK = '••••••••'
_SALT = b'fieldtrack-app-secrets-v1'
_ITERATIONS = 200_000


class SecretDecryptionError(Exception):
    """The stored value cannot be decrypted (usually SECRET_KEY changed)."""


@lru_cache(maxsize=4)
def _fernet_for(secret_key: str) -> Fernet:
    derived = hashlib.pbkdf2_hmac('sha256', secret_key.encode('utf-8'), _SALT, _ITERATIONS, dklen=32)
    return Fernet(base64.urlsafe_b64encode(derived))


def _fernet() -> Fernet:
    return _fernet_for(str(settings.SECRET_KEY))


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_secret(value: str) -> str:
    if not value or is_encrypted(value):
        return value or ''
    return PREFIX + _fernet().encrypt(value.encode('utf-8')).decode('ascii')


def decrypt_secret(value: str) -> str:
    if not is_encrypted(value):
        return value or ''
    try:
        return _fernet().decrypt(value[len(PREFIX):].encode('ascii')).decode('utf-8')
    except InvalidToken as exc:
        # Never fall back to returning ciphertext: callers would send it upstream.
        raise SecretDecryptionError('Stored secret cannot be decrypted; re-enter it in Settings.') from exc


def mask_secret(value: str, visible: int = 4) -> str:
    """Display form: only the last few characters, and only of long secrets."""
    if not value:
        return ''
    return MASK + value[-visible:] if len(value) >= 12 else MASK


class EncryptedTextField(models.TextField):
    """Text encrypted in the database and plain in Python.

    A value that can no longer be decrypted loads as an empty string so one
    lost key cannot take down every page; Settings health reports it as missing.
    """

    def from_db_value(self, value, expression, connection):
        if value is None:
            return value
        try:
            return decrypt_secret(value)
        except SecretDecryptionError:
            return ''

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        return encrypt_secret(value) if value else value


def _map_api_keys(value, transform):
    """Copy of a JSON structure with every ``api_key`` value transformed."""
    if isinstance(value, dict):
        return {
            key: transform(item) if key == 'api_key' and isinstance(item, str) else _map_api_keys(item, transform)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_map_api_keys(item, transform) for item in value]
    return value


def _decrypt_or_blank(value):
    try:
        return decrypt_secret(value)
    except SecretDecryptionError:
        return ''


class ApiKeyJSONField(models.JSONField):
    """JSONField whose nested ``api_key`` values are encrypted in the database."""

    def from_db_value(self, value, expression, connection):
        return _map_api_keys(super().from_db_value(value, expression, connection), _decrypt_or_blank)

    def get_prep_value(self, value):
        return super().get_prep_value(_map_api_keys(value, encrypt_secret))


def decrypt_api_keys_json(value):
    """Migration helper: raw JSON column value back to plain nested keys."""
    data = json.loads(value) if isinstance(value, str) else value
    return json.dumps(_map_api_keys(data, decrypt_secret))


def rewrite_text_column(schema_editor, model, field_name, transform):
    """Migration helper: rewrite a secret column without going through the field."""
    table = schema_editor.quote_name(model._meta.db_table)
    column = schema_editor.quote_name(model._meta.get_field(field_name).column)
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f'SELECT id, {column} FROM {table}')
        for pk, value in cursor.fetchall():
            if value:
                cursor.execute(f'UPDATE {table} SET {column} = %s WHERE id = %s', [transform(value), pk])
