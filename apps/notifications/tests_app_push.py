"""Notifications on the phone: who gets them, what they say, and what happens when Firebase refuses."""
import base64
import json
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from urllib3.exceptions import NewConnectionError

from apps.accounts import sessions
from apps.accounts.models import AppDevice
from apps.accounts.tests_app_sessions import APP, PASSWORD, SECRET
from apps.notifications import app_push, outbox
from apps.notifications.models import Notification, OutboxMessage

TOKEN = 'fcm:' + 'T' * 60


def answer(status, code=None):
    return MagicMock(status_code=status, json=lambda: {'error': {'details': [{'errorCode': code}] if code else []}})


class AppPushTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(email='rahim@example.com', password=PASSWORD, role='staff')
        cls.phone = AppDevice.objects.create(user=cls.user, token_hash='h', push_token=TOKEN)

    def setUp(self):
        self.enterContext(patch.object(app_push, 'account', return_value=('project-1', MagicMock(valid=True, token='access'))))
        self.post = self.enterContext(patch('requests.post', return_value=answer(200)))

    def notify(self, kind='task_assigned', **values):
        return Notification.objects.create(recipient=self.user, title='New task', message='Install the unit', notif_type=kind, **values)

    def message(self):
        return OutboxMessage.objects.get(kind='app_push')

    def test_it_goes_through_the_outbox(self):
        row = self.notify(link='/staff/my-tasks/?task=7')
        self.post.assert_not_called()
        outbox.drain()
        self.assertEqual(self.message().status, OutboxMessage.SENT)
        self.assertEqual(self.post.call_args.args[0], 'https://fcm.googleapis.com/v1/projects/project-1/messages:send')
        sent = self.post.call_args.kwargs['json']['message']
        self.assertEqual(sent['token'], TOKEN)
        self.assertEqual(sent['notification'], {'title': 'New task', 'body': 'Install the unit'})
        self.assertEqual(sent['data'], {'url': '/staff/my-tasks/?task=7', 'id': str(row.pk), 'type': 'task_assigned'})
        self.assertEqual(sent['android']['priority'], 'HIGH')

    def test_each_kind_has_its_channel_and_its_page(self):
        for kind, message, channel, url in (
                ('announcement', 'Eid', 'announcements', '/notifications/'), ('task_updated', 'x', 'tasks', '/staff/my-tasks/'),
                ('missing', 'Please remember to check out.', 'attendance', '/staff/check-in/'),
                ('missing', 'Submit a missing-checkout correction.', 'attendance', '/attendance/forgot-checkout/')):
            row = Notification(pk=1, title='t', message=message, notif_type=kind)
            sent = app_push.build_message(TOKEN, row)['message']
            self.assertEqual((sent['android']['notification']['channel_id'], sent['data']['url']), (channel, url), kind)

    def test_who_gets_none(self):
        self.notify(actor=self.user)  # their own work
        self.notify('role_changed')  # not worth a sound
        AppDevice.objects.update(push_token='')
        self.notify()
        self.assertFalse(OutboxMessage.objects.filter(kind='app_push').exists())

    def test_many_at_once(self):
        others = [get_user_model().objects.create_user(email=f'p{n}@example.com', password='x', role='staff') for n in range(3)]
        Notification.objects.bulk_create([Notification(recipient=user, title='t', notif_type='notice') for user in [*others, self.user]])
        self.assertEqual(self.message().payload['device'], self.phone.pk)

    def test_signed_out_or_read_before_it_was_sent(self):
        row = self.notify()
        Notification.objects.filter(pk=row.pk).update(is_read=True)
        self.notify()
        AppDevice.objects.update(is_active=False)
        outbox.drain()
        self.post.assert_not_called()

    def test_a_phone_without_the_app_is_forgotten(self):
        for refusal in (answer(404), answer(400, 'UNREGISTERED'), answer(403, 'SENDER_ID_MISMATCH')):
            AppDevice.objects.update(push_token=TOKEN)
            self.post.return_value = refusal
            self.notify()
            outbox.drain()
            self.assertEqual(AppDevice.objects.get().push_token, '')

    def test_what_is_tried_again(self):
        unreachable = requests.exceptions.ConnectionError(MagicMock(reason=NewConnectionError(None, 'no route')))
        for result, status in ((answer(503), 'pending'), (answer(429), 'pending'), (answer(401), 'pending'), (unreachable, 'pending'),
                               (answer(400), 'failed'), (requests.exceptions.ReadTimeout(), 'unclear')):
            OutboxMessage.objects.all().delete()
            self.post.side_effect = [result]
            self.notify()
            with self.assertLogs('apps.notifications.outbox', 'WARNING') as logs:
                outbox.drain()
            self.assertEqual(self.message().status, status, result)
            self.assertNotIn(TOKEN, ''.join(logs.output))
        self.assertEqual(AppDevice.objects.get().push_token, TOKEN)


class ServiceAccountTests(TestCase):
    def setUp(self):
        app_push._read.cache_clear()
        self.addCleanup(app_push._read.cache_clear)

    def test_plain_and_base64(self):
        text = json.dumps({'project_id': 'p-1', 'private_key': 'k'})
        with patch('google.oauth2.service_account.Credentials.from_service_account_info', return_value='credentials') as read:
            for raw in (text, base64.b64encode(text.encode()).decode()):
                with override_settings(FCM_SERVICE_ACCOUNT=raw):
                    self.assertEqual(app_push.account(), ('p-1', 'credentials'))
            self.assertEqual(read.call_args.args[0]['private_key'], 'k')

    def test_missing_or_broken(self):
        with override_settings(FCM_SERVICE_ACCOUNT=''):
            self.assertIsNone(app_push.account())
        with override_settings(FCM_SERVICE_ACCOUNT='{"project_id": "p", "private_key": "very-secret"}'):
            with self.assertLogs('apps.notifications.app_push', 'ERROR') as logs:
                self.assertIsNone(app_push.account())
        self.assertNotIn('very-secret', ''.join(logs.output))


@override_settings(ALLOWED_HOSTS=['*'])
class TokenTests(TestCase):
    URL = '/notifications/push/app/'

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(email='rahim@example.com', password=PASSWORD, role='staff')

    def sign_in(self, secret):
        client = self.client_class(SERVER_NAME='track.example', HTTP_USER_AGENT=APP)
        if secret:
            client.cookies[sessions.COOKIE] = secret
        with patch('apps.accounts.views.time.sleep'):
            client.post('/login/', {'email': self.user.email, 'password': PASSWORD})
        return client

    def test_the_app_registers_its_address_and_signing_out_removes_it(self):
        other = AppDevice.objects.create(user=self.user, token_hash='old', push_token=TOKEN)
        app = self.sign_in(SECRET)
        with patch.object(app_push, 'account', return_value=('p', None)):
            self.assertEqual(app.post(self.URL, {'token': TOKEN}).json(), {'active': True})
        self.assertEqual(app.post(self.URL, {'token': TOKEN}).json(), {'active': False})  # no Firebase on the server: the app shows its news itself
        other.refresh_from_db()
        self.assertEqual(other.push_token, '')
        device = AppDevice.objects.get(is_active=True, push_token=TOKEN)
        app.post('/logout/')
        device.refresh_from_db()
        self.assertEqual(device.push_token, '')

    def test_who_may_not(self):
        self.assertEqual(self.sign_in(None).post(self.URL, {'token': TOKEN}).status_code, 403)
        self.assertEqual(self.sign_in(SECRET).post(self.URL, {'token': 'bad token'}).status_code, 400)
        self.assertEqual(self.client.post(self.URL, {'token': TOKEN}).status_code, 302)
