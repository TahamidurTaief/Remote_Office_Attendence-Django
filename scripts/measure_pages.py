"""Size and queries of every page an administrator can open from the menus, page 2 of the lists, and one record of each kind.

    python scripts/measure_pages.py [--json out.json] [--compare before.json] [--only crm] [--all]

Uses the configured database. Reads only, apart from its own sign-in. Every page is asked twice: the second answer counts, as on
a normal visit. Prints the pages over the limits (120 KB of HTML, 30 queries, 12 on dashboards, 300 ms, 500 for reports), or all with --all.
"""
import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fieldtrack.settings')
import django  # noqa: E402

django.setup()

from django.apps import apps  # noqa: E402
from django.conf import settings  # noqa: E402
from django.contrib.auth import get_user_model  # noqa: E402
from django.db import connection  # noqa: E402
from django.test import Client  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402
from django.urls import NoReverseMatch, reverse  # noqa: E402

from apps.accounts.navigation import ADMIN_NAV, SHORTCUTS, STAFF_NAV, iter_pages  # noqa: E402

BYTES, QUERIES, DASHBOARD_QUERIES, MILLISECONDS = 120 * 1024, 30, 12, 300
REPORT_MILLISECONDS = 500
DASHBOARDS = ('admin_panel:dashboard', 'staff:home', 'crm:overview')
DETAILS = {
    'employees:employee_detail': 'employees.Employee', 'employees:employee_timeline': 'employees.Employee', 'leave:admin_balance_detail': 'employees.EmployeeProfile',
    'projects:project_detail': 'projects.Project', 'projects:project_edit': 'projects.Project', 'projects:project_gantt': 'projects.Project',
    'projects:project_task_edit': 'projects.ProjectTask', 'crm:lead_detail': 'crm.Lead', 'crm:lead_edit': 'crm.Lead', 'crm:opportunity_detail': 'crm.Opportunity',
    'crm:account_detail': 'crm.Account', 'crm:quotation_detail': 'crm.Quotation', 'crm:quotation_edit': 'crm.Quotation', 'crm:contract_detail': 'crm.AMCContract',
    'crm:ticket_detail': 'crm.ServiceTicket', 'payroll:payroll_run_detail': 'payroll.PayrollRun', 'admin_panel:attendance_detail': 'attendance.Attendance',
}
EXTRA = ('admin_panel:schedule_month', 'admin_panel:schedule_calendar', 'crm:lead_add', 'crm:opportunity_add', 'crm:quotation_add', 'expense:staff_expense_list',
         'leave:staff_dashboard', 'staff:home', 'staff:check_in', 'staff:attendance', 'projects:global_task_add', 'projects:project_add')


def pages():
    seen = {}
    for item in (*iter_pages(ADMIN_NAV), *SHORTCUTS, *iter_pages(STAFF_NAV)):
        seen.setdefault(item.url_name, None)
    for name in (*seen, *EXTRA):
        try:
            seen[name] = reverse(name)
        except NoReverseMatch:
            seen[name] = None
    for name, label in DETAILS.items():
        record = apps.get_model(label).objects.order_by('-pk').first()
        try:
            seen[name] = record and reverse(name, args=[record.pk])
        except NoReverseMatch:
            seen[name] = None
    return seen


def measure(client, url):
    client.get(url)
    times = []
    for _ in range(2):
        with CaptureQueriesContext(connection) as captured:
            started = time.perf_counter()
            answer = client.get(url)
            body = b''.join(answer.streaming_content) if answer.streaming else answer.content
            times.append((time.perf_counter() - started) * 1000)
    return {'status': answer.status_code, 'bytes': len(body), 'queries': len(captured), 'ms': round(min(times)),
            'db_ms': round(sum(float(item['time']) for item in captured.captured_queries) * 1000), 'more': b'page=2' in body}


def main():
    ask = argparse.ArgumentParser()
    ask.add_argument('--json'), ask.add_argument('--compare'), ask.add_argument('--only', default=''), ask.add_argument('--all', action='store_true')
    ask.add_argument('--part', default='1/1', help='1/2 and 2/2 side by side take half the time')
    options = ask.parse_args()
    settings.ALLOWED_HOSTS = [*settings.ALLOWED_HOSTS, 'testserver']
    client = Client(raise_request_exception=False)
    logging.disable(logging.CRITICAL)
    client.force_login(get_user_model().objects.filter(is_superuser=True, is_active=True).first())
    before = json.loads(Path(options.compare).read_text()) if options.compare else {}
    found = {}
    part, parts = map(int, options.part.split('/'))
    for number, (name, url) in enumerate(pages().items()):
        if number % parts != part - 1 or not url or not name.startswith(options.only):
            continue
        found[name] = measure(client, url)
        if found[name]['more']:
            found[f'{name} page 2'] = measure(client, f'{url}?page=2')
    over = 0
    for name, now in sorted(found.items(), key=lambda pair: -pair[1]['bytes']):
        most = DASHBOARD_QUERIES if name in DASHBOARDS else QUERIES
        bad = now['bytes'] > BYTES or now['queries'] > most or now['ms'] > (REPORT_MILLISECONDS if ':reports_' in name else MILLISECONDS) or now['status'] >= 400
        over += bad
        if bad or options.all:
            was = before.get(name)
            old = f" (was {was['bytes'] / 1024:.0f} KB, {was['queries']} q, {was['ms']} ms)" if was else ''
            print(f"{'OVER' if bad else 'ok  '} {name:48} {now['status']} {now['bytes'] / 1024:6.0f} KB {now['queries']:4} q {now['ms']:5} ms {now['db_ms']:5} db{old}")
    print(f'{len(found)} pages, {over} over a limit')
    if options.json:
        Path(options.json).write_text(json.dumps(found, indent=1))
    return bool(over)


if __name__ == '__main__':
    sys.exit(main())
