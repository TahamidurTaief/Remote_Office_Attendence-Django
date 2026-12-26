"""Many signed-in people at once against a local copy of the application.

    python scripts/load_test.py prepare people.json --users 500          # signs invented people in (needs the database settings)
    python scripts/load_test.py run people.json --url http://127.0.0.1:8011 --seconds 60 --pid <gunicorn master>
    python scripts/load_test.py burst people.json --url http://127.0.0.1:8011   # everybody clicks in the same second

``run``: every person keeps a page open that asks for news every --poll seconds and opens another page every --think seconds on
average (random, so that people do not march in step). Every answer that is not 200 counts as an error, a redirect to the sign-in
included. ``prepare`` refuses a database without "load" in its name (see seed_load.py), the other two every address but this machine.
"""
import argparse
import asyncio
import json
import os
import random
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

STAFF_PAGES = (('/staff/home/', 5), ('/staff/my-tasks/', 3), ('/staff/attendance/', 2), ('/notifications/', 2), ('/staff/check-in/', 2))
ADMIN_PAGES = (('/dashboard/', 4), ('/employees/master/', 2), ('/projects/', 2), ('/projects/tasks/', 1), ('/admin-panel/attendance/', 2),
               ('/expense/admin/', 1), ('/crm/', 2), ('/crm/leads/', 2), ('/notifications/', 1), ('/schedule/', 1))
POLL = '/notifications/feed/'


def prepare(options):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fieldtrack.settings')
    import django
    django.setup()
    from django.conf import settings
    from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user_model
    from django.contrib.sessions.backends.db import SessionStore
    from django.db import connection
    from django.urls import Resolver404, resolve
    from apps.accounts.models import Role, UserRoleAssignment, UserSession
    if 'load' not in str(connection.settings_dict['NAME']):
        sys.exit('This database is not called "...load...". Nothing was changed.')
    for path, _ in (*STAFF_PAGES, *ADMIN_PAGES, (POLL, 1)):
        try:
            resolve(path)
        except Resolver404:
            sys.exit(f'No such page: {path}')
    users = list(get_user_model().objects.filter(email__startswith='load', is_active=True).order_by('pk')[:options.users])
    if len(users) < options.users:
        sys.exit(f'Only {len(users)} invented people: run seed_load.py with more.')
    admins = max(1, len(users) // 10)
    boss = Role.objects.get(code=options.admin_role)
    people = []
    UserSession.objects.filter(user__in=users).delete()
    for number, user in enumerate(users):
        if number < admins:
            UserRoleAssignment.objects.get_or_create(user=user, role=boss)
            user.refresh_from_db()
        session = SessionStore()
        session[SESSION_KEY], session[BACKEND_SESSION_KEY] = str(user.pk), settings.AUTHENTICATION_BACKENDS[0]
        session[HASH_SESSION_KEY], session['signed_in_at'] = user.get_session_auth_hash(), int(time.time())
        session.create()
        UserSession.objects.create(user=user, session_key=session.session_key, device_id=f'load{number}')
        people.append({'cookie': f'{settings.SESSION_COOKIE_NAME}={session.session_key}', 'admin': number < admins})
    Path(options.people).write_text(json.dumps(people))
    print(f'{len(people)} people signed in, {admins} of them with the role {boss.code}')


class Person:
    def __init__(self, data, host, port, results):
        self.cookie, self.admin, self.host, self.port, self.results = data['cookie'], data['admin'], host, port, results
        self.cursor = self.version = None
        pages = ADMIN_PAGES if self.admin else STAFF_PAGES
        self.pages, self.weights = zip(*pages)

    async def get(self, path, kind, accept='text/html'):
        started, status, body = time.perf_counter(), 0, b''
        try:
            async with asyncio.timeout(60):
                reader, writer = await asyncio.open_connection(self.host, self.port)
                writer.write(f'GET {path} HTTP/1.1\r\nHost: localhost\r\nCookie: {self.cookie}\r\nAccept: {accept}\r\nAccept-Encoding: gzip\r\n'
                             'X-Forwarded-Proto: https\r\nX-FT-User-Active: 0\r\nConnection: close\r\n\r\n'.encode())
                raw = await reader.read(-1)
                writer.close()
                head, _, body = raw.partition(b'\r\n\r\n')
                status = int(head.split(b' ', 2)[1])
        except (TimeoutError, OSError, IndexError, ValueError):
            pass
        self.results.append((kind, path.split('?')[0], status, (time.perf_counter() - started) * 1000, started))
        return body

    async def poll(self):
        import gzip
        question = POLL if self.cursor is None else f'{POLL}?after={self.cursor}'
        if self.version:
            question += f'&version={self.version}'
        body = await self.get(question, 'poll', 'application/json')
        try:
            answer = json.loads(gzip.decompress(body) if body[:2] == b'\x1f\x8b' else body)
            self.version = answer.get('version')
            self.cursor = answer.get('next_cursor', self.cursor)
        except (ValueError, OSError):
            pass

    async def polling(self, every, end):
        await asyncio.sleep(random.random() * every)
        while time.perf_counter() < end:
            await self.poll()
            await asyncio.sleep(min(every, max(0, end - time.perf_counter())))

    async def reading(self, think, end):
        await asyncio.sleep(min(random.random() * think, end - time.perf_counter()))
        while time.perf_counter() < end:
            await self.get(random.choices(self.pages, self.weights)[0], 'admin page' if self.admin else 'staff page')
            await asyncio.sleep(min(random.uniform(.5, 1.5) * think, max(0, end - time.perf_counter())))


def cpu_seconds(pid):
    """Processor time of the workers of a gunicorn master so far."""
    total, tick = 0, os.sysconf('SC_CLK_TCK')
    for entry in Path('/proc').iterdir():
        if entry.name.isdigit():
            try:
                fields = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
            except OSError:
                continue
            if int(fields[1]) == pid:
                total += (int(fields[11]) + int(fields[12])) / tick
    return total


def report(results, seconds, cpu, details):
    def line(name, rows):
        times = sorted(row[3] for row in rows)
        at = lambda share: times[min(len(times) - 1, int(len(times) * share))]
        bad = sum(row[2] != 200 for row in rows)
        print(f'{name:30} {len(rows):6} {len(rows) / seconds:7.1f}/s {at(.5):7.0f} {at(.95):7.0f} {at(.99):7.0f} {times[-1]:7.0f} ms  {bad} errors')
    print(f"{'':30} {'count':>6} {'':>9} {'p50':>7} {'p95':>7} {'p99':>7} {'max':>7}")
    for kind in sorted({row[0] for row in results}):
        line(kind, [row for row in results if row[0] == kind])
    line('all', results)
    if details:
        for path in sorted({row[1] for row in results}):
            line('  ' + path, [row for row in results if row[1] == path])
    if cpu is not None:
        print(f'workers used {cpu:.1f} s of processor time in {seconds:.0f} s: {cpu / seconds:.2f} cores')
    codes = {}
    for row in results:
        codes[row[2]] = codes.get(row[2], 0) + 1
    print('answers by status (0 = none within 60 s):', codes)


async def load(options):
    url = urlsplit(options.url)
    if url.hostname not in ('127.0.0.1', 'localhost', '::1'):
        sys.exit('Only for a copy on this machine.')
    results = []
    people = [Person(data, url.hostname, url.port or 80, results) for data in json.loads(Path(options.people).read_text())]
    before, started = cpu_seconds(options.pid) if options.pid else None, time.perf_counter()
    if options.command == 'burst':
        await asyncio.gather(*(person.get(person.pages[0], 'admin page' if person.admin else 'staff page') for person in people))
    else:
        end = started + options.seconds
        # A server that falls behind leaves requests open at the end; they are waited for and counted.
        await asyncio.gather(*(person.polling(options.poll, end) for person in people), *(person.reading(options.think, end) for person in people))
    seconds = time.perf_counter() - started
    print(f'{len(people)} people, {options.command}, {seconds:.0f} s')
    report(results, seconds, cpu_seconds(options.pid) - before if options.pid else None, options.details)
    return any(row[2] != 200 for row in results)


def main():
    ask = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ask.add_argument('command', choices=('prepare', 'run', 'burst')), ask.add_argument('people')
    ask.add_argument('--users', type=int, default=500), ask.add_argument('--admin-role', default='admin')
    ask.add_argument('--url', default='http://127.0.0.1:8011'), ask.add_argument('--seconds', type=int, default=60)
    ask.add_argument('--poll', type=float, default=10), ask.add_argument('--think', type=float, default=30)
    ask.add_argument('--pid', type=int), ask.add_argument('--details', action='store_true')
    options = ask.parse_args()
    if options.command == 'prepare':
        return prepare(options)
    return asyncio.run(load(options))


if __name__ == '__main__':
    sys.exit(main())
