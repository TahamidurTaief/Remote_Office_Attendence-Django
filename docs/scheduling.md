# Scheduled jobs

FieldTrack has no background worker. A scheduler (cron, or Coolify **Scheduled Tasks**) starts these commands.
All of them can safely run twice: a second run finds nothing left to do. Times are Asia/Dhaka.

| Command | When | What it does |
|---|---|---|
| `crm_followup_digest` | every 5 minutes | Reminder 15 minutes before a follow-up; one morning summary from 09:00 (both in Settings → CRM) |
| `crm_sla_check` | every 5 minutes | Tells owner and manager once when the first response to a lead is late |
| `crm_assign_unassigned` | every 10 minutes | Gives leads without an owner to a sales person who is not on leave |
| `crm_expire_quotations` | daily | Warns before and marks quotations whose validity ended |
| `crm_amc_renewals` | daily | Renewal reminders 60, 30 and 7 days before an AMC contract ends; closes ended ones |
| `crm_stale_leads` | daily | Points owners to leads and deals without activity |
| `run_daily_attendance_jobs` | daily, after the last shift | Runs `reconcile_coverage`, then `mark_daily_absences`, for yesterday. Stops at the first error, so absences are never marked on incomplete data |
| `send_missing_checkout_reminders` | every 15 minutes | Reminds people who forgot to check out |
| `dispatch_event_reminders` | every minute | Calendar reminders |
| `generate_ot_candidates` | daily, after the attendance jobs | Overtime requests from yesterday's attendance |
| `check_expiring_documents` | daily | Employee documents that expire soon |
| `check_workflow_sla` | every 15 minutes | Passes requests whose approval is late on to the next role |
| `reactivate_suspended` | daily | Ends suspensions whose date has passed |
| `run_backup --type auto_daily` | daily | Database and media backup, once a day; does nothing until the daily backup is switched on under Backups |

## Crontab

`CRON_TZ` makes cron use Dhaka time on a server that runs in UTC. `flock -n` skips a run while the previous one is still working.

```cron
CRON_TZ=Asia/Dhaka
# m   h  dom mon dow
*/5   *  *   *   *   cd /app && flock -n /tmp/crm_followup.lock python manage.py crm_followup_digest
*/5   *  *   *   *   cd /app && flock -n /tmp/crm_sla.lock python manage.py crm_sla_check
*/10  *  *   *   *   cd /app && flock -n /tmp/crm_assign.lock python manage.py crm_assign_unassigned
*     *  *   *   *   cd /app && flock -n /tmp/events.lock python manage.py dispatch_event_reminders
*/15  *  *   *   *   cd /app && flock -n /tmp/checkout.lock python manage.py send_missing_checkout_reminders
*/15  *  *   *   *   cd /app && flock -n /tmp/workflow.lock python manage.py check_workflow_sla
5     0  *   *   *   cd /app && python manage.py crm_expire_quotations
10    0  *   *   *   cd /app && python manage.py reactivate_suspended
0     2  *   *   *   cd /app && python manage.py run_backup --type auto_daily
30    2  *   *   *   cd /app && python manage.py run_daily_attendance_jobs
0     3  *   *   *   cd /app && python manage.py generate_ot_candidates
0     8  *   *   *   cd /app && python manage.py check_expiring_documents
30    8  *   *   *   cd /app && python manage.py crm_amc_renewals
40    8  *   *   *   cd /app && python manage.py crm_stale_leads
```

In Coolify add one scheduled task per line, with the part after `cd /app &&` as its command. Coolify uses the time zone
of the server; subtract six hours from the times above when that is UTC.

## Checking them

- Settings → Data & Audit → Scheduled Jobs shows the last runs of every job in this table with their counts and errors. "Never" means that a job is not scheduled.
- The dashboard shows when attendance coverage was last reconciled. "Never" means that `run_daily_attendance_jobs` is not scheduled.
- `python manage.py run_daily_attendance_jobs --date 2026-12-22 --dry-run` shows what a day would change, without changing it.
- A failed command exits with a non-zero status, which Coolify reports. The CRM jobs go on with the other companies first.
