"""Helpers for tests."""
import gc
import threading
import time

from django.contrib.staticfiles.handlers import StaticFilesHandler
from django.db import connection

_turn = threading.RLock()


def _one_request_at_a_time(application):
    handler = StaticFilesHandler(application)

    def serve(environ, start_response):
        with _turn:
            return handler(environ, start_response)
    return serve


class LiveServerDatabaseMixin:
    """Put before (Static)LiveServerTestCase.

    With an in-memory SQLite database Django lets the test and all threads of the live server use one connection. When two
    of them do so at the same moment SQLite reports "API misuse" and a request fails. Here they take turns. Real servers,
    and the tests on PostgreSQL, have a connection per thread and are left alone.
    """
    if connection.vendor == 'sqlite':
        static_handler = staticmethod(_one_request_at_a_time)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if connection.vendor == 'sqlite':
            def take_turns(execute, *args):
                with _turn:
                    return execute(*args)
            cls.enterClassContext(connection.execute_wrapper(take_turns))


def wait_for_server_threads(seconds=20):
    """Call after a live-server test has closed its browser.

    Django does not wait for the threads that answer the last requests. Each may still hold a database connection: the next
    test then finds a locked table on SQLite, and PostgreSQL refuses to drop the test database.
    """
    deadline = time.monotonic() + seconds
    for thread in threading.enumerate():
        if 'process_request_thread' in thread.name:
            thread.join(max(0, deadline - time.monotonic()))
            if thread.is_alive():
                raise AssertionError(f'{thread.name} is still answering a request')
    gc.collect()  # cursors of requests that were cut off


def migrate_to_latest():
    """Add as a cleanup to tests that go back to an old migration.

    Going back in one app also removes the tables of every app that depends on it. Going forward again in that one app
    does not bring them back, and the tests that follow miss them.
    """
    from django.db.migrations.executor import MigrationExecutor
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())
