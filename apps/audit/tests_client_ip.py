from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import CustomUser, LoginProtection
from apps.audit.utils import get_trusted_client_ip


class ClientAddressTests(SimpleTestCase):
    def address(self, remote, forwarded=None):
        extra = {'HTTP_X_FORWARDED_FOR': forwarded} if forwarded is not None else {}
        return get_trusted_client_ip(RequestFactory().get('/', REMOTE_ADDR=remote, **extra))

    def test_a_visitor_cannot_choose_the_address(self):
        self.assertEqual(self.address('203.0.113.7', '1.2.3.4'), '203.0.113.7')
        self.assertEqual(self.address('172.18.0.2', '1.2.3.4, 203.0.113.7'), '203.0.113.7')
        self.assertEqual(self.address('172.18.0.2', '1.2.3.4, 203.0.113.7, 10.0.0.5'), '203.0.113.7')

    def test_people_behind_the_proxy_are_told_apart(self):
        self.assertEqual(self.address('172.18.0.2', '203.0.113.7'), '203.0.113.7')
        self.assertEqual(self.address('172.18.0.2', '192.168.1.20'), '192.168.1.20')

    def test_rubbish_falls_back_to_the_connection(self):
        self.assertEqual(self.address('172.18.0.2', '<script>'), '172.18.0.2')
        self.assertEqual(self.address('172.18.0.2'), '172.18.0.2')
        self.assertEqual(get_trusted_client_ip(None), '')

    @override_settings(TRUST_X_FORWARDED_FOR=True)
    def test_a_trusted_chain_uses_the_first_address(self):
        self.assertEqual(self.address('203.0.113.1', '203.0.113.7, 203.0.113.1'), '203.0.113.7')

    @override_settings(TRUST_X_FORWARDED_FOR=True)
    def test_a_trusted_chain_still_needs_a_real_address(self):
        self.assertEqual(self.address('203.0.113.1', '<script>'), '203.0.113.1')

    @override_settings(TRUSTED_PROXY_NETWORKS=['172.18.0.2/32'])
    def test_only_the_configured_proxy_is_believed(self):
        self.assertEqual(self.address('172.18.0.2', '203.0.113.7'), '203.0.113.7')
        self.assertEqual(self.address('192.168.1.20', '1.2.3.4'), '192.168.1.20')
        self.assertEqual(self.address('172.18.0.2', '1.2.3.4, 192.168.1.20'), '192.168.1.20')


@override_settings(TRUSTED_PROXY_NETWORKS=['172.18.0.2/32'])
class SpoofingTests(TestCase):
    """Every limit counts the real address, so a changing X-Forwarded-For does not reset it."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_sign_in_records_the_real_address(self):
        CustomUser.objects.create_user(email='victim@example.test', password='x-Pass-12345')
        for number in range(3):
            self.client.post(reverse('accounts:login'), {'email': 'victim@example.test', 'username': 'victim@example.test', 'password': 'wrong'},
                             REMOTE_ADDR='203.0.113.9', HTTP_X_FORWARDED_FOR=f'10.9.8.{number}')
        self.assertEqual(set(LoginProtection.objects.values_list('ip', flat=True)), {'203.0.113.9'})

    def test_password_reset_and_inbound_api_use_the_same_helper(self):
        from apps.accounts import password_reset_service
        from apps.crm import api
        request = RequestFactory().get('/', REMOTE_ADDR='203.0.113.9', HTTP_X_FORWARDED_FOR='1.2.3.4')
        self.assertEqual({password_reset_service._client_ip(request), api.client_ip(request)}, {'203.0.113.9'})

    def test_a_forged_header_does_not_reset_the_inbound_limit(self):
        statuses = [self.client.post('/api/crm/inbound/leads/', b'{}', content_type='application/json', REMOTE_ADDR='203.0.113.9',
                                     HTTP_X_FORWARDED_FOR=f'1.2.3.{number}', HTTP_X_CRM_KEY='crm_x').status_code for number in range(21)]
        self.assertEqual((set(statuses[:20]), statuses[20]), ({401}, 429))
