import datetime
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.attendance.models import DailyAttendanceJobRun
from apps.tenants.jobs import RecordedJob


class Command(RecordedJob, BaseCommand):
    help = (
        "Run daily attendance closing jobs in sequence: "
        "1) reconcile_coverage, 2) mark_daily_absences. Stops immediately on error."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            type=str,
            help="Target date in YYYY-MM-DD format (defaults to yesterday).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Simulate both jobs without persisting coverage, absences, or job run logs.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Force re-running even if the target date already succeeded.",
        )

    def _resolve_target_date(self, date_str):
        today = timezone.localdate()
        if date_str:
            try:
                target_date = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError as exc:
                raise CommandError("Invalid --date format. Expected YYYY-MM-DD.") from exc
        else:
            target_date = today - datetime.timedelta(days=1)

        if target_date >= today:
            raise CommandError("Cannot run daily attendance jobs for today or future dates.")
        return target_date

    def handle(self, *args, **options):
        target_date = self._resolve_target_date(options.get("date"))
        date_str = target_date.strftime("%Y-%m-%d")
        dry_run = bool(options.get("dry_run"))
        force = bool(options.get("force"))

        if (
            not dry_run
            and not force
            and DailyAttendanceJobRun.objects.filter(target_date=target_date, status="success").exists()
        ):
            self.stdout.write(
                self.style.SUCCESS(
                    f"Daily attendance jobs already completed for {date_str}; skipping duplicate run."
                )
            )
            return

        run_log = None
        if not dry_run:
            run_log = DailyAttendanceJobRun.objects.create(
                target_date=target_date,
                status="running",
            )

        def _mark_failed(exc):
            if run_log is not None:
                run_log.status = "failed"
                run_log.completed_at = timezone.now()
                run_log.error_message = str(exc)
                run_log.save(update_fields=["status", "completed_at", "error_message"])

        self.stdout.write(f"Step 1/2: Running reconcile_coverage for {date_str} (dry_run={dry_run})...")
        try:
            call_command(
                "reconcile_coverage",
                date=date_str,
                dry_run=dry_run,
                stdout=self.stdout,
                stderr=self.stderr,
            )
        except Exception as exc:
            _mark_failed(exc)
            if isinstance(exc, CommandError):
                raise
            raise CommandError(f"reconcile_coverage failed; aborting mark_daily_absences: {exc}") from exc

        self.stdout.write(f"Step 2/2: Running mark_daily_absences for {date_str} (dry_run={dry_run})...")
        try:
            call_command(
                "mark_daily_absences",
                date=date_str,
                dry_run=dry_run,
                stdout=self.stdout,
                stderr=self.stderr,
            )
        except Exception as exc:
            _mark_failed(exc)
            if isinstance(exc, CommandError):
                raise
            raise CommandError(f"mark_daily_absences failed: {exc}") from exc

        if run_log is not None:
            run_log.status = "success"
            run_log.completed_at = timezone.now()
            run_log.save(update_fields=["status", "completed_at"])

        self.stdout.write(
            self.style.SUCCESS(
                f"Daily attendance jobs finished for {date_str} (dry_run={dry_run})."
            )
        )
