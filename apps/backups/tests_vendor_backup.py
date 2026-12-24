import os
import sqlite3
import subprocess
import tempfile
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
import unittest
from django.db import connection
from django.test import TransactionTestCase

from apps.backups import utils as backup_utils
from apps.backups.models import BackupRecord, GoogleDriveConfig
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile

User = get_user_model()


class VendorAwareBackupTests(TransactionTestCase):
    """SQLite cannot copy a database while a write transaction is open, and TestCase always holds one."""

    def create_records(self):
        cls = self
        cls.branch = Branch.objects.create(
            name="Backup Synthetic Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.user = User.objects.create_user(email="bkp_emp@example.com", password="pass", role="staff")
        cls.emp = EmployeeProfile.objects.create(
            user=cls.user,
            employee_id="BKP-001",
            full_name="Synthetic Backup User",
            phone="01760000001",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2024, 1, 1),
        )

    def setUp(self):
        self.create_records()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.patch_dir = patch.object(backup_utils, "BACKUP_DIR", self.tmp_dir.name)
        self.patch_cleanup = patch.object(backup_utils, "cleanup_old_backups")
        self.patch_dir.start()
        self.patch_cleanup.start()
        self.addCleanup(self.patch_dir.stop)
        self.addCleanup(self.patch_cleanup.stop)

    @unittest.skipUnless(connection.vendor == "sqlite", "SQLite-only backup path")
    def test_1_sqlite_backup_round_trip_contains_synthetic_records(self):
        record = backup_utils.create_backup(backup_type="manual", created_by=self.user)
        self.assertEqual(record.status, "completed")
        self.assertTrue(os.path.exists(record.file_path))

        db_path = record.file_path.replace(".json", ".sqlite3")
        self.assertTrue(os.path.exists(db_path))
        self.assertGreater(os.path.getsize(db_path), 0)

        conn = sqlite3.connect(db_path)
        try:
            branch_names = [r[0] for r in conn.execute("SELECT name FROM branches_branch").fetchall()]
            emp_ids = [r[0] for r in conn.execute("SELECT employee_id FROM employees_employeeprofile").fetchall()]
        finally:
            conn.close()

        self.assertIn("Backup Synthetic Branch", branch_names)
        self.assertIn("BKP-001", emp_ids)

    @patch("apps.backups.utils.upload_to_drive")
    @patch("shutil.which", return_value="/usr/bin/pg_dump")
    @patch("subprocess.run")
    def test_2_postgresql_nonzero_exit_fails_without_upload_or_completed_status(
        self, mock_run, _mock_which, mock_upload
    ):
        mock_run.return_value = SimpleNamespace(returncode=1, stderr="connection refused", stdout="")

        with (
            patch("django.db.connection.vendor", "postgresql"),
            patch.dict("django.db.connection.settings_dict", {"NAME": "prod_db", "HOST": "db", "PORT": "5432", "USER": "pg", "PASSWORD": "secret"}, clear=False),
        ):
            with self.assertRaises(RuntimeError):
                backup_utils.create_backup(backup_type="manual", created_by=self.user)

        rec = BackupRecord.objects.latest("id")
        self.assertEqual(rec.status, "failed")
        self.assertIn("pg_dump failed", rec.error_message)
        self.assertNotIn("secret", rec.error_message)
        mock_upload.assert_not_called()

        # Verify subprocess called with arg array, shell=False, isolated env
        call_kwargs = mock_run.call_args.kwargs
        self.assertFalse(call_kwargs["shell"])
        self.assertEqual(set(call_kwargs["env"]) - {"SYSTEMROOT"}, {"PATH", "PGPASSWORD"})
        self.assertGreater(call_kwargs["timeout"], 0)
        self.assertFalse(os.path.exists(rec.file_path.replace(".json", ".sql")))

    @patch("apps.backups.utils.upload_to_drive")
    @patch("shutil.which", return_value=None)
    def test_3_postgresql_missing_pg_dump_fails_visibly(self, _mock_which, mock_upload):
        with patch("django.db.connection.vendor", "postgresql"):
            with self.assertRaises(RuntimeError) as ctx:
                backup_utils.create_backup(backup_type="manual", created_by=self.user)

        self.assertIn("pg_dump utility not found", str(ctx.exception))
        rec = BackupRecord.objects.latest("id")
        self.assertEqual(rec.status, "failed")
        self.assertIn("pg_dump utility not found", rec.error_message)
        self.assertEqual(os.listdir(self.tmp_dir.name), [])
        mock_upload.assert_not_called()

    def test_removing_a_backup_also_removes_the_database_copy(self):
        for suffix in (".json", ".sql", ".sqlite3"):
            with open(os.path.join(self.tmp_dir.name, "b1" + suffix), "w") as handle:
                handle.write("x")
        keep = os.path.join(self.tmp_dir.name, "b2.sql")
        with open(keep, "w") as handle:
            handle.write("x")
        backup_utils.remove_backup_files(os.path.join(self.tmp_dir.name, "b1.json"))
        self.assertEqual(os.listdir(self.tmp_dir.name), ["b2.sql"])

    @patch("apps.backups.utils.upload_to_drive")
    @patch("shutil.which", return_value="/usr/bin/pg_dump")
    @patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["pg_dump"], timeout=300))
    def test_4_postgresql_timeout_fails_and_cleans_temp_file(self, _mock_run, _mock_which, mock_upload):
        with (
            patch("django.db.connection.vendor", "postgresql"),
            patch.dict("django.db.connection.settings_dict", {"NAME": "prod_db"}, clear=False),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                backup_utils.create_backup(backup_type="manual", created_by=self.user)

        self.assertIn("timed out", str(ctx.exception))
        rec = BackupRecord.objects.latest("id")
        self.assertEqual(rec.status, "failed")
        mock_upload.assert_not_called()
        leftover_tmp = [f for f in os.listdir(self.tmp_dir.name) if f.endswith(".tmp")]
        self.assertEqual(leftover_tmp, [])

    @patch("apps.backups.utils.upload_to_drive")
    def test_5_encryption_or_upload_failure_handled_safely(self, mock_upload):
        cfg = GoogleDriveConfig.get_config()
        cfg.encryption_enabled = True
        cfg.master_key_wrapped = "invalid-wrapped-key"
        cfg.is_enabled = True
        cfg.auto_upload_to_drive = True
        cfg.save()

        # Encryption failure -> failed status, no upload
        with patch("apps.backups.utils.encrypt_file", side_effect=ValueError("bad key")):
            with self.assertRaises(RuntimeError):
                backup_utils.create_backup(backup_type="manual", created_by=self.user)

        rec_enc = BackupRecord.objects.latest("id")
        self.assertEqual(rec_enc.status, "failed")
        self.assertIn("Encryption failed", rec_enc.error_message)
        self.assertEqual(os.listdir(self.tmp_dir.name), [], "staff data was left behind unencrypted")
        mock_upload.assert_not_called()

        # Upload failure after valid unencrypted backup -> gdrive_uploaded stays False, error recorded
        cfg.encryption_enabled = False
        cfg.master_key_wrapped = ""
        cfg.save()
        mock_upload.side_effect = RuntimeError("Drive network error")

        rec_up = backup_utils.create_backup(backup_type="manual", created_by=self.user)
        self.assertEqual(rec_up.status, "completed")
        self.assertFalse(rec_up.gdrive_uploaded)
        self.assertIn("Drive upload failed", rec_up.error_message)

    @unittest.skipUnless(connection.vendor == "sqlite", "SQLite-only backup path")
    def test_6_open_write_transaction_gives_an_error_instead_of_hanging(self):
        from django.db import transaction
        path = os.path.join(self.tmp_dir.name, "locked.sqlite3")
        with patch.object(backup_utils, "SQLITE_BACKUP_TIMEOUT", 0.2), transaction.atomic():
            Branch.objects.create(name="Uncommitted", latitude=1, longitude=1, radius_meters=50)
            with self.assertRaisesMessage(RuntimeError, "database is busy"):
                backup_utils._backup_sqlite(path)
        self.assertEqual([f for f in os.listdir(self.tmp_dir.name) if f.endswith(".tmp")], [])


@unittest.skipUnless(connection.vendor == "postgresql", "Needs a real PostgreSQL server")
class PostgresBackupRestoreTests(TransactionTestCase):
    """The .sql copy restores into an empty database with every row, using the real pg_dump and psql."""

    def setUp(self):
        import shutil
        for tool in ("pg_dump", "psql"):
            self.assertTrue(shutil.which(tool), f"{tool} must be installed where backups run")
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        for patcher in (patch.object(backup_utils, "BACKUP_DIR", self.tmp_dir.name),
                        patch.object(backup_utils, "cleanup_old_backups")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user = User.objects.create_user(email="pg_bkp@example.com", password="pass", role="staff")

    def run_psql(self, database, *args):
        config = connection.settings_dict
        env = dict(os.environ, PGPASSWORD=str(config.get("PASSWORD") or ""))
        done = subprocess.run(
            ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-h", str(config["HOST"] or "localhost"),
             "-p", str(config["PORT"] or 5432), "-U", str(config["USER"]), "-d", database, *args],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-1000:])
        return done.stdout

    def test_round_trip_keeps_every_row(self):
        from apps.audit.models import AuditEvent
        from apps.backups.models import GoogleDriveConfig
        from apps.crm.models import Account
        from apps.tenants.models import Tenant
        tenant = Tenant.objects.create(name="Backup tenant", slug="backup-tenant")
        Account.objects.create(tenant=tenant, name="আলোক স্কুল")
        GoogleDriveConfig.get_config()  # otherwise made on first use, which is after the dump
        audited = AuditEvent.objects.count()
        self.assertGreater(audited, 0)
        record = backup_utils.create_backup(backup_type="manual", created_by=self.user)
        self.assertEqual(record.status, "completed")
        dump = record.file_path.replace(".json", ".sql")

        scratch = f"{connection.settings_dict['NAME']}_restore"
        with connection.cursor() as cursor:
            cursor.execute(f'DROP DATABASE IF EXISTS "{scratch}"')
            cursor.execute(f'CREATE DATABASE "{scratch}" TEMPLATE template0')
        try:
            self.run_psql(scratch, "-q", "-f", dump)
            with connection.cursor() as cursor:
                # The audit log goes on after the dump was made ("backup completed"), so it is compared below.
                tables = [name for name in connection.introspection.table_names(cursor) if name != 'audit_auditevent']
                query = " UNION ALL ".join(f"SELECT '{name}', count(*) FROM \"{name}\"" for name in tables) + " ORDER BY 1"
                cursor.execute(query)
                expected = [f"{name}|{count}" for name, count in cursor.fetchall()]
            self.assertEqual(self.run_psql(scratch, "-At", "-c", query).split(), expected)
            self.assertIn("crm_account|1", expected)
            self.assertGreaterEqual(int(self.run_psql(scratch, "-At", "-c", "SELECT count(*) FROM audit_auditevent")), audited)
            self.assertEqual(self.run_psql(scratch, "-At", "-c", "SELECT name FROM crm_account").strip(), "আলোক স্কুল")
        finally:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP DATABASE IF EXISTS "{scratch}"')

    def test_missing_pg_dump_leaves_no_file_and_no_secret(self):
        with (patch("shutil.which", return_value=None),
              patch.dict(connection.settings_dict, {"PASSWORD": "very-secret-value"}),
              self.assertRaisesMessage(RuntimeError, "pg_dump utility not found")):
            backup_utils.create_backup(backup_type="manual", created_by=self.user)
        record = BackupRecord.objects.latest("id")
        self.assertEqual(record.status, "failed")
        self.assertNotIn("very-secret-value", record.error_message)
        self.assertEqual(os.listdir(self.tmp_dir.name), [])
