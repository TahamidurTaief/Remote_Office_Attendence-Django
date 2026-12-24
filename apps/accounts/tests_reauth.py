import sys
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import UserSession

User = get_user_model()


class PasswordAgainTests(TestCase):
    """require_reauth steps aside while the word "test" is on the command line, so these tests take it off."""
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)
        cls.owner = User.objects.create_superuser(email='owner@example.test', password='x-Pass-12345')

    def setUp(self):
        cache.clear()
        patch = mock.patch.object(sys, 'argv', ['manage.py', 'runserver'])
        patch.start()
        self.addCleanup(patch.stop)
        self.client.force_login(self.owner)
        UserSession.objects.get_or_create(user=self.owner, session_key=self.client.session.session_key, defaults={'device_id': 'd'})

    def confirm(self, target):
        return self.client.post(reverse('accounts:security_reauth'), {'reauth_credential': 'x-Pass-12345', 'target_url': target})

    def test_sensitive_pages_ask_again_and_open_afterwards(self):
        pages = [reverse(name) for name in ('settings:security', 'settings:integrations', 'backups:backup_list')]
        for page in pages:
            self.assertTemplateUsed(self.client.get(page), 'accounts/reauth.html')
        self.assertRedirects(self.confirm(pages[0]), pages[0], fetch_redirect_response=False)
        for page in pages:
            self.assertTemplateNotUsed(self.client.get(page), 'accounts/reauth.html')

    def test_ordinary_settings_do_not_ask(self):
        for name in ('settings:company', 'settings:crm', 'settings:jobs'):
            self.assertTemplateNotUsed(self.client.get(reverse(name)), 'accounts/reauth.html')

    def test_action_returns_to_the_page_with_its_button(self):
        home = 'http://testserver' + reverse('backups:backup_list')
        response = self.client.post(reverse('backups:delete_backup', args=[1]), HTTP_REFERER=home)
        self.assertEqual(response.context['target_url'], reverse('backups:backup_list'))
        response = self.client.post(reverse('backups:execute_import'), HTTP_ACCEPT='application/json')
        self.assertEqual((response.status_code, response.json()['status']), (403, 'error'))

    def test_confirmation_never_leads_to_another_site(self):
        for target in ('https://evil.example/', '//evil.example/', 'javascript:alert(1)', '/\\evil.example', '\t//evil.example', 'http:evil.example'):
            self.assertRedirects(self.confirm(target), '/', fetch_redirect_response=False)
