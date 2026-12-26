"""Emails and push messages: sent after the commit, tried again when they did not leave, and never sent twice."""
import os
import smtplib
import threading
import time
import unittest
from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.notifications import outbox
from apps.notifications.dispatch import log_activity, send_email_notification
from apps.notifications.models import Notification, OutboxMessage, WebPushSubscription, WorkerHeartbeat
from apps.tenants.models import Tenant

LOCMEM = 'django.core.mail.backends.locmem.EmailBackend.send_messages'


def one():
    return OutboxMessage.objects.get()


def make_due():
    OutboxMessage.objects.update(next_try=timezone.now())


class EmailTests(TestCase):
    def test_the_request_only_writes_it_down(self):
        with patch(LOCMEM) as send:
            self.assertTrue(send_email_notification('a@example.com', 'Hello', 'Text'))
        send.assert_not_called()
        outbox.drain()
        self.assertEqual([(m.to, m.subject, m.body) for m in mail.outbox], [(['a@example.com'], 'Hello', 'Text')])
        self.assertEqual((one().status, one().payload), (OutboxMessage.SENT, {}))
        self.assertEqual(outbox.drain(), 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_refused_email_is_tried_again(self):
        send_email_notification('a@example.com', 'Hello', 'Text')
        with patch(LOCMEM, side_effect=smtplib.SMTPServerDisconnected), patch('django.core.mail.backends.locmem.EmailBackend.open', side_effect=OSError):
            self.assertEqual(outbox.drain(), 1)
        message = one()
        self.assertEqual((message.status, message.attempts), (OutboxMessage.PENDING, 1))
        self.assertGreater(message.next_try, timezone.now() + timedelta(seconds=25))
        self.assertEqual(outbox.drain(), 0)  # not before its time
        make_due()
        self.assertEqual(outbox.drain(), 1)
        self.assertEqual((one().status, len(mail.outbox)), (OutboxMessage.SENT, 1))

    def test_an_email_that_may_have_arrived_is_not_sent_again(self):
        send_email_notification('a@example.com', 'Hello', 'Text')
        with patch(LOCMEM, side_effect=TimeoutError), self.assertLogs('apps.notifications.outbox', 'ERROR') as logs:
            outbox.drain()
        self.assertEqual(one().status, OutboxMessage.UNCLEAR)
        self.assertNotIn('a@example.com', ''.join(logs.output))
        make_due()
        outbox.tidy()
        self.assertEqual((outbox.drain(), len(mail.outbox)), (0, 0))

    def test_it_ends_after_the_last_attempt(self):
        send_email_notification('a@example.com', 'Hello', 'Text')
        with patch(LOCMEM, side_effect=smtplib.SMTPDataError(451, b'later')):
            for _ in range(outbox.MAX_ATTEMPTS + 2):
                make_due()
                outbox.drain()
        self.assertEqual((one().status, one().attempts), (OutboxMessage.FAILED, outbox.MAX_ATTEMPTS))

    def test_a_header_cannot_be_smuggled_in(self):
        send_email_notification('a@example.com', 'Hello\nBcc: b@example.com', 'Text')
        outbox.drain()
        self.assertEqual((mail.outbox[0].subject, mail.outbox[0].bcc), ('Hello Bcc: b@example.com', []))

    def test_the_same_key_is_sent_once(self):
        for _ in range(3):
            send_email_notification('a@example.com', 'Hello', 'Text', unique_key='k')
        outbox.drain()
        send_email_notification('a@example.com', 'Hello', 'Text', unique_key='k')
        outbox.drain()
        self.assertEqual(len(mail.outbox), 1)

    def test_work_that_was_rolled_back_announces_nothing(self):
        with self.assertRaises(ValueError), transaction.atomic():
            send_email_notification('a@example.com', 'Hello', 'Text')
            raise ValueError
        self.assertEqual(outbox.drain(), 0)

    def test_an_activity_reaches_everybody_once(self):
        users = [get_user_model().objects.create_user(email=f'{name}@example.com', password='x-Unit-7788') for name in 'abc']
        log_activity(users[0], 'moved', users[0], notify_users=users[1:], email_also=True)
        outbox.drain()
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ['b@example.com', 'c@example.com'])


@override_settings(WEB_PUSH_PRIVATE_KEY='test-key', WEB_PUSH_SUBJECT='mailto:a@example.com')
class PushTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email='a@example.com', password='x-Unit-7788')
        tenant = Tenant.objects.filter(status='active').first() or Tenant.objects.create(name='T', slug='t', status='active')
        for number in '01':
            WebPushSubscription.objects.create(user=self.user, tenant=tenant, endpoint=f'https://push.example.com/{number}', endpoint_hash=number,
                                               p256dh='p', auth='a')

    def tell(self, **values):
        return Notification.objects.create(**{'recipient': self.user, 'notif_type': 'task_assigned', 'title': 'Task', 'message': 'Do it', **values})

    def test_only_the_device_that_failed_is_tried_again(self):
        self.tell()
        answers = {'https://push.example.com/0': 503, 'https://push.example.com/1': 201}
        with patch('apps.notifications.web_push.webpush', side_effect=lambda subscription_info, **_: MagicMock(status_code=answers[subscription_info['endpoint']])) as push:
            outbox.drain()
            self.assertEqual(push.call_count, 2)
            answers['https://push.example.com/0'] = 201
            make_due()
            outbox.drain()
            self.assertEqual([call.kwargs['subscription_info']['endpoint'][-1] for call in push.call_args_list].count('1'), 1)
            self.assertEqual(push.call_count, 3)
        self.assertFalse(OutboxMessage.objects.exclude(status=OutboxMessage.SENT).exists())

    def test_a_device_that_is_gone_is_forgotten(self):
        self.tell()
        with patch('apps.notifications.web_push.webpush', return_value=MagicMock(status_code=410)):
            outbox.drain()
        self.assertFalse(WebPushSubscription.objects.filter(is_active=True).exists())
        self.assertEqual(OutboxMessage.objects.filter(status=OutboxMessage.PENDING).count(), 0)

    def test_nobody_gets_a_push_about_their_own_work(self):
        self.tell(actor=self.user)
        self.assertFalse(OutboxMessage.objects.exists())


class WorkerTests(TestCase):
    def test_once_sends_and_shows_a_sign_of_life(self):
        send_email_notification('a@example.com', 'Hello', 'Text')
        out = StringIO()
        call_command('run_worker', '--once', stdout=out)
        self.assertIn('1 messages', out.getvalue())
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(outbox.state()['alive'])

    @override_settings(STORAGES={**settings.STORAGES, 'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})  # CI: no collectstatic
    def test_settings_show_a_worker_that_stopped(self):
        self.client.force_login(get_user_model().objects.create_superuser(email='boss@example.com', password='x-Unit-7788'))
        page = reverse('settings:jobs')
        self.assertContains(self.client.get(page), 'Not started yet')
        now = timezone.now()
        WorkerHeartbeat.objects.create(name=outbox.WORKER, started_at=now, seen_at=now)
        self.assertContains(self.client.get(page), 'Running')
        WorkerHeartbeat.objects.update(seen_at=now - timedelta(minutes=5))
        self.assertContains(self.client.get(page), 'Stopped')

    def test_a_message_of_a_worker_that_died_is_not_sent_again(self):
        send_email_notification('a@example.com', 'Hello', 'Text')
        outbox.claim()  # and then the power went off
        self.assertEqual(outbox.drain(), 0)
        OutboxMessage.objects.update(claimed_at=timezone.now() - timedelta(minutes=11))
        with self.assertLogs('apps.notifications.outbox', 'ERROR'):
            outbox.tidy()
        self.assertEqual((one().status, outbox.drain()), (OutboxMessage.UNCLEAR, 0))


@unittest.skipIf(connection.vendor != 'postgresql' and os.getenv('REQUIRE_POSTGRES_TESTS') != '1', 'Needs the row locks of PostgreSQL')
class ParallelWorkersTests(TransactionTestCase):
    def test_every_message_goes_to_one_worker_and_nobody_waits(self):
        self.assertTrue(connection.features.has_select_for_update_skip_locked)
        for number in range(60):
            send_email_notification(f'{number}@example.com', 'Hello', 'Text')
        sent, start = [], threading.Barrier(6)

        def work():
            try:
                start.wait()
                outbox.drain()
            finally:
                connection.close()

        with patch.dict(outbox.HANDLERS, email=lambda payload: (time.sleep(.01), sent.append(payload['to']))):
            threads = [threading.Thread(target=work) for _ in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual((len(sent), len(set(sent))), (60, 60))
        self.assertEqual(set(OutboxMessage.objects.values_list('status', 'attempts')), {(OutboxMessage.SENT, 1)})

    def test_a_locked_message_is_passed_over(self):
        for number in range(2):
            send_email_notification(f'{number}@example.com', 'Hello', 'Text')
        first = OutboxMessage.objects.order_by('pk').first()
        taken = []

        def other():
            try:
                taken.append(outbox.claim().pk)
            finally:
                connection.close()

        with transaction.atomic():
            OutboxMessage.objects.select_for_update().get(pk=first.pk)
            thread = threading.Thread(target=other)
            thread.start()
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.assertNotEqual(taken, [first.pk])
        self.assertEqual(len(taken), 1)
