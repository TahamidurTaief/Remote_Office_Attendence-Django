"""Sends what waits in the outbox (emails, push messages), and publishes and takes down announcements on time. Runs beside the web server until it is stopped."""
import logging
import signal
import threading
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, InterfaceError, close_old_connections, connection
from django.utils import timezone

from apps.announcements.services import run_due
from apps.notifications import outbox

logger = logging.getLogger(__name__)
STUCK_SECONDS = 300
TIDY_SECONDS = 600


class Sender(threading.Thread):
    def __init__(self, stop):
        super().__init__(daemon=True)
        self.stop, self.last = stop, time.monotonic()

    def run(self):
        while not self.stop.is_set():
            self.last = time.monotonic()
            try:
                close_old_connections()
                if not outbox.deliver_next():
                    outbox.wait(self.stop)
            except (DatabaseError, InterfaceError) as problem:
                logger.error('The outbox cannot be read (%s). Next try in 5 seconds.', type(problem).__name__)
                connection.close()
                self.stop.wait(5)
        connection.close()


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument('--threads', type=int, default=2, help='Messages sent at the same time (default 2)')
        parser.add_argument('--once', action='store_true', help='Send what is due and end, for a server that can only run scheduled commands')

    def handle(self, *args, threads, once, **options):
        started = timezone.now()
        outbox.beat(started)
        outbox.tidy()
        if once:
            run_due()
            self.stdout.write(f'{outbox.drain()} messages handled.')
            outbox.beat(started)
            return
        stop = threading.Event()
        for name in (signal.SIGTERM, signal.SIGINT):
            signal.signal(name, lambda *_: stop.set())
        senders = [Sender(stop) for _ in range(max(1, threads))]
        for sender in senders:
            sender.start()
        self.stdout.write(f'Worker started with {len(senders)} threads.')
        tidied = time.monotonic()
        while not stop.wait(outbox.BEAT_SECONDS):
            # Without this check a worker that hangs would look alive. Whoever started it starts it again.
            if any(not sender.is_alive() or time.monotonic() - sender.last > STUCK_SECONDS for sender in senders):
                raise CommandError('A sender stopped working.')
            try:
                close_old_connections()
                outbox.beat(started)
                run_due()
                if time.monotonic() - tidied > TIDY_SECONDS:
                    outbox.tidy()
                    tidied = time.monotonic()
            except (DatabaseError, InterfaceError) as problem:
                logger.error('No sign of life could be written (%s).', type(problem).__name__)
                connection.close()
        for sender in senders:  # what is being sent is finished first
            sender.join(timeout=25)
        self.stdout.write('Worker stopped.')
