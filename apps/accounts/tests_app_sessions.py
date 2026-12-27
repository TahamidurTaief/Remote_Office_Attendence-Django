"""One session in the Android app and one in a browser: how long each lives, and what ends them."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts import sessions
from apps.accounts.models import AppDevice, UserSession

APP = 'Mozilla/5.0 (Linux; Android 13; wv) Version/4.0 Chrome/120.0 Mobile Safari/537.36 SigntechApp/2.2.0'
WEB = 'Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0 Safari/537.36'
PASSWORD = 'Correct-Horse-9'
SECRET, OTHER_SECRET = 'a' * 43, 'b' * 43


@override_settings(ALLOWED_HOSTS=['*'])
class AppSessionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(email='rahim@example.com', password=PASSWORD, role='staff')

    def setUp(self):
        self.enterContext(patch('apps.accounts.views.time.sleep'))

    def sign_in(self, agent=WEB, secret=None, user=None):
        # Any server name but "testserver": for that one the middleware invents the session a test did not make.
        client = self.client_class(SERVER_NAME='track.example', HTTP_USER_AGENT=agent)
        if secret:
            client.cookies[sessions.COOKIE] = secret
        answer = client.post('/login/', {'email': (user or self.user).email, 'password': PASSWORD})
        self.assertEqual(answer.status_code, 302, answer.content[:300])
        return client

    def is_in(self, client):
        return client.get('/security/heartbeat/', HTTP_ACCEPT='application/json').status_code == 200

    def row(self, client):
        return UserSession.objects.get(session_key=client.session.session_key)

    def later(self, client, **time):
        """As if the last sign of life, and the sign-in, were so long ago."""
        ago = timezone.now() - timedelta(**time)
        UserSession.objects.filter(pk=self.row(client).pk).update(last_activity=ago, login_time=ago)

    def test_app_and_browser_stay_signed_in_side_by_side(self):
        app, web = self.sign_in(APP, SECRET), self.sign_in()
        self.assertEqual((self.row(app).kind, self.row(web).kind), ('app', 'web'))
        self.assertTrue(self.is_in(app) and self.is_in(web))

    def test_only_one_of_each_kind(self):
        app, web = self.sign_in(APP, SECRET), self.sign_in()
        second_web = self.sign_in()
        self.assertEqual([self.is_in(c) for c in (app, web, second_web)], [True, False, True])
        second_app = self.sign_in(APP, OTHER_SECRET)
        self.assertEqual([self.is_in(c) for c in (app, second_web, second_app)], [False, True, True])
        self.assertEqual(AppDevice.objects.filter(user=self.user, is_active=True).count(), 1)

    def test_the_app_stays_for_days_and_the_browser_does_not(self):
        app, web = self.sign_in(APP, SECRET), self.sign_in()
        self.later(app, days=29)
        self.later(web, minutes=31)
        self.assertEqual((self.is_in(app), self.is_in(web)), (True, False))
        self.later(app, days=30, minutes=1)
        self.assertFalse(self.is_in(app))
        self.assertFalse(AppDevice.objects.get().is_active)

    def test_the_name_of_the_app_alone_gives_a_browser_session(self):
        for secret in (None, 'too-short', 'x' * 40 + '!!!!'):
            client = self.sign_in(APP, secret)
            self.assertEqual(self.row(client).kind, 'web')
            self.later(client, minutes=31)
            self.assertFalse(self.is_in(client))
        self.assertEqual(self.row(self.sign_in(WEB, SECRET)).kind, 'web')
        self.assertFalse(AppDevice.objects.exists())

    def test_a_copied_session_cookie_is_worth_nothing_without_the_phone(self):
        for secret in (None, OTHER_SECRET):
            app = self.sign_in(APP, SECRET)
            thief = self.client_class(SERVER_NAME='track.example', HTTP_USER_AGENT=APP)
            thief.cookies['sessionid'] = app.cookies['sessionid'].value
            if secret:
                thief.cookies[sessions.COOKIE] = secret
            self.assertFalse(self.is_in(thief))
            self.assertFalse(self.is_in(app))  # and the copied session is over for good

    def test_the_secret_itself_is_not_stored(self):
        self.sign_in(APP, SECRET)
        self.assertNotIn(SECRET, str(list(AppDevice.objects.values())))

    def test_the_next_person_on_the_phone_ends_the_session_of_the_one_before(self):
        other = get_user_model().objects.create_user(email='karim@example.com', password=PASSWORD, role='staff')
        first = self.sign_in(APP, SECRET)
        AppDevice.objects.update(push_token='address-of-rahim')
        second = self.sign_in(APP, SECRET, other)
        self.assertEqual((self.is_in(first), self.is_in(second)), (False, True))
        device = AppDevice.objects.get()
        self.assertEqual((device.user, device.push_token), (other, ''))

    def test_signing_out_of_one_leaves_the_other(self):
        app, web = self.sign_in(APP, SECRET), self.sign_in()
        AppDevice.objects.update(push_token='address')
        app.post('/logout/')
        self.assertEqual((self.is_in(app), self.is_in(web)), (False, True))
        device = AppDevice.objects.get()
        self.assertEqual((device.is_active, device.push_token), (False, ''))

    def test_a_new_password_ends_both(self):
        app, web = self.sign_in(APP, SECRET), self.sign_in()
        answer = web.post('/change-password/', {'old_password': PASSWORD, 'new_password1': 'Another-Horse-8', 'new_password2': 'Another-Horse-8'})
        self.assertRedirects(answer, '/login/', fetch_redirect_response=False)
        self.assertEqual((self.is_in(app), self.is_in(web)), (False, False))
        self.assertIn('Please sign in again', web.get('/login/').content.decode())

    def test_a_password_set_by_somebody_else_ends_both(self):
        app, web = self.sign_in(APP, SECRET), self.sign_in()
        user = get_user_model().objects.get(pk=self.user.pk)
        user.set_password('Another-Horse-8')
        user.save(update_fields=['password'])
        self.assertFalse(UserSession.objects.filter(user=user, is_active=True).exists())
        self.assertEqual((self.is_in(app), self.is_in(web)), (False, False))

    def test_switching_the_account_off_ends_both(self):
        app, web = self.sign_in(APP, SECRET), self.sign_in()
        AppDevice.objects.update(push_token='address')
        user = get_user_model().objects.get(pk=self.user.pk)
        user.is_active = False
        user.save()
        self.assertFalse(UserSession.objects.filter(user=user, is_active=True).exists())
        self.assertEqual(AppDevice.objects.get().push_token, '')
        user.is_active = True
        user.save()
        self.assertEqual((self.is_in(app), self.is_in(web)), (False, False))  # they do not come back

    def test_renaming_somebody_signs_nobody_out(self):
        app = self.sign_in(APP, SECRET)
        user = get_user_model().objects.get(pk=self.user.pk)
        user.phone = '01711000000'
        user.save()
        self.assertTrue(self.is_in(app))

    def test_the_lock_screen_does_not_wait_in_the_app(self):
        self.assertIn('ftLockScreen(0,', self.sign_in(APP, SECRET).get('/notifications/').content.decode())
        self.assertIn('ftLockScreen(30,', self.sign_in().get('/notifications/').content.decode())
