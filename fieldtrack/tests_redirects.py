import re
from pathlib import Path

from django.conf import settings
from django.test import RequestFactory, SimpleTestCase

from fieldtrack.redirects import came_from, local_path

FOREIGN = ('https://evil.example/', '//evil.example/', '///evil.example', '/\\evil.example', '\\\\evil.example', 'javascript:alert(1)',
           'http:evil.example', 'https:///evil.example', ' //evil.example', '/\t/evil.example', '/a\r\nSet-Cookie: x=1', 'http://testserver@evil.example/',
           'http://testserver.evil.example/', '', None)


class LocalPathTests(SimpleTestCase):
    def setUp(self):
        self.request = RequestFactory().get('/')

    def test_foreign_targets_fall_back(self):
        for target in FOREIGN:
            with self.subTest(target):
                self.assertEqual(local_path(self.request, target, '/home/'), '/home/')

    def test_own_pages_become_relative(self):
        for target, path in (('/crm/?q=a&b=//x', '/crm/?q=a&b=//x'), ('http://testserver/crm/?q=1#top', '/crm/?q=1'), ('http://testserver', '/')):
            with self.subTest(target):
                self.assertEqual(local_path(self.request, target), path)

    def test_the_page_before(self):
        self.request.META['HTTP_REFERER'] = 'http://testserver/leave/'
        self.assertEqual(came_from(self.request), '/leave/')
        self.request.META['HTTP_REFERER'] = 'https://evil.example/'
        self.assertEqual(came_from(self.request), '')

    def test_views_do_not_read_raw_addresses(self):
        """The visitor's address and the page before come from one helper each."""
        raw = re.compile(r"HTTP_REFERER|REMOTE_ADDR|HTTP_X_FORWARDED_FOR|HTTP_X_REAL_IP")
        allowed = {'apps/audit/utils.py', 'fieldtrack/redirects.py', 'fieldtrack/settings.py',
                   'apps/audit/views.py'}  # urlparse(...).path, only to mark the active menu entry
        found = [name for path in [*Path(settings.BASE_DIR, 'apps').rglob('*.py'), *Path(settings.BASE_DIR, 'fieldtrack').glob('*.py')]
                 if 'tests' not in (name := path.relative_to(settings.BASE_DIR).as_posix()) and '/test_' not in name
                 and name not in allowed and raw.search(path.read_text(encoding='utf-8'))]
        self.assertEqual(found, [])
