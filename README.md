# FieldTrack — Remote Office Attendance & Workforce ERP

Django application for field/remote attendance tracking, leave, payroll, and executive analytics.

## Daily Attendance Cron (Coolify Scheduled Task)

Reports require daily coverage reconciliation (`reconcile_coverage`) before marking absences (`mark_daily_absences`). Without it, unpunched working days appear as **Review** instead of **Absent** and monthly Attendance % remains **Unavailable**.

In **Coolify → Resource → Scheduled Tasks**, add a daily task:

- **Frequency**: `0 1 * * *` (01:00 AM daily, `Asia/Dhaka` — or `0 19 * * *` if Coolify runs in UTC)
- **Command** (one-liner):

```bash
python manage.py run_daily_attendance_jobs
```

What `run_daily_attendance_jobs` does:
1. Runs `reconcile_coverage` first (creates `AttendanceCoverageRecord` attestations for yesterday).
2. Stops immediately if step 1 fails (does not run absence marking).
3. Runs `mark_daily_absences` next.
4. Logs each execution in `DailyAttendanceJobRun`, displayed on the Admin Executive Dashboard (`Last run: <time>, <N> missing days`).

Optional flags for manual recovery/backfill:

```bash
python manage.py run_daily_attendance_jobs --date YYYY-MM-DD
python manage.py run_daily_attendance_jobs --date YYYY-MM-DD --dry-run
```
