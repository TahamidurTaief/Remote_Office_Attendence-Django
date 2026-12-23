"""scripts/check_secrets.py keeps credentials and database copies out of Git."""
from django.test import SimpleTestCase

from scripts import check_secrets as guard


class SecretGuardTests(SimpleTestCase):
    def test_repository_is_clean(self):
        try:
            findings = guard.scan_repository()
        except (FileNotFoundError, guard.subprocess.CalledProcessError):
            self.skipTest('Not running inside a Git checkout')
        self.assertEqual(findings, [])

    def test_forbidden_files(self):
        for path in ('.env', 'deploy/.env.production', 'db.sqlite3', 'x/db_old.sqlite3-wal', 'android.keystore',
                     'certs/site.pem', 'backups/files/b.json', 'backups/pre_seed/a.txt', 'media/a.webp',
                     'tmp/restart.txt', 'nightly.dump', 'config/service-account-prod.json'):
            self.assertTrue(guard.scan_path(path), path)
        for path in ('.env.example', 'apps/backups/models.py', 'static/manifest.json', 'docs/database.md'):
            self.assertFalse(guard.scan_path(path), path)

    def test_secret_values(self):
        # Assembled at run time so that this file does not trip the guard itself.
        random_part = 'aB3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ'
        for text in ('key = "AI' + 'za' + random_part + '"',
                     'token: gh' + 'p_' + random_part + 'x',
                     '-----BEGIN ' + 'PRIVATE KEY-----\\nMIIEvQIBADANBgkqhkiG9w0BAQEF',
                     'DATABASE_URL=postgres' + '://erp:Zk81qLm2@db.internal.net:5432/erp',
                     'SMTP_PASS' + 'WORD = "' + random_part + '"'):
            self.assertTrue(guard.scan_text(text), text[:20])

    def test_ordinary_code_passes(self):
        for text in ('SECRET_KEY=change_me_to_a_secure_random_string_min_32_chars_in_production',
                     "password = request.POST.get('password')", '{% csrf_token %}',
                     'postgres://db_user:change_me@db_host:5432/db_name',
                     "api_key = EncryptedTextField(help_text='Stored encrypted')",
                     'csrf_token_from_cookie = read_the_token_from_the_cookie_value'):
            self.assertEqual(guard.scan_text(text), [], text)
