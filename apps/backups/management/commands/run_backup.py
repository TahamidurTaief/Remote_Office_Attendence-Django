from datetime import timedelta
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from apps.backups.utils import create_backup
from apps.backups.exporter import create_portable_backup
from apps.backups.models import BackupRecord, GoogleDriveConfig
from apps.tenants.jobs import RecordedJob


class Command(RecordedJob, BaseCommand):
    help = "Run scheduled backup"

    def add_arguments(self, parser):
        parser.add_argument(
            "--type",
            type=str,
            default="auto_daily",
            choices=["manual", "auto_daily", "auto_3day"],
            help="Backup type",
        )
        parser.add_argument(
            "--format",
            type=str,
            default="legacy",
            choices=["legacy", "portable"],
            help="Backup format (legacy JSON+DB or portable ZIP archive)",
        )

    def handle(self, *args, **options):
        backup_type = options["type"]
        config = GoogleDriveConfig.get_config()

        if backup_type == "auto_daily":
            if not config.auto_daily_enabled:
                self.stdout.write("Daily backup disabled. Skipping.")
                return
            if BackupRecord.objects.filter(backup_type="auto_daily", status="completed", created_at__date=timezone.localdate()).exists():
                self.stdout.write("The daily backup of today exists already.")
                return
        elif backup_type == "auto_3day":
            if not config.auto_3day_enabled:
                self.stdout.write("3-day backup disabled. Skipping.")
                return
            if config.last_backup_at:
                next_backup = config.last_backup_at + timedelta(days=3)
                if timezone.now() < next_backup:
                    self.stdout.write("Too soon for 3-day backup.")
                    return

        self.stdout.write(f"Running {backup_type} backup...")

        try:
            if options.get("format") == "portable":
                backup = create_portable_backup(backup_type=backup_type)
            else:
                backup = create_backup(backup_type=backup_type)

            config.last_backup_at = timezone.now()
            config.save(update_fields=["last_backup_at", "updated_at"])

            self.stdout.write(
                self.style.SUCCESS(
                    "Backup complete: "
                    f"{backup.file_name} "
                    f"({backup.record_count} records, "
                    f"{backup.file_size / 1024:.1f} KB)"
                )
            )

            if backup.gdrive_uploaded:
                self.stdout.write("✓ Uploaded to Google Drive")

        except Exception as e:
            raise CommandError(f"Backup failed: {e}") from e  # the scheduler must see it
