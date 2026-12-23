from django.test import RequestFactory, SimpleTestCase, override_settings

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
