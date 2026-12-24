"""A list that is filtered says so: the value of every filter is in its field again when the page comes back."""
from html.parser import HTMLParser

from django.template import Context, Template
from django.test import SimpleTestCase
from django.urls import NoReverseMatch, reverse
from django_cotton.compiler_regex import CottonCompiler

from apps.accounts.navigation import ADMIN_NAV, SHORTCUTS, iter_pages
from apps.crm.tests.base import CRMTestCase
from apps.crm.tests.test_pages import Records

TEXT = 'zq "7" & Co'
SAMPLES = {'date': '2026-11-03', 'month': '2026-11', 'number': '3'}
# These apply only together; test_dates_of_a_report asks for all of them.
TOGETHER = {('admin_panel:dashboard', 'start_date'), ('admin_panel:dashboard', 'end_date'), ('crm:reports', 'period'), ('crm:reports', 'from'), ('crm:reports', 'to')}


class Fields(HTMLParser):
    """Fields of the forms that ask with GET."""

    def __init__(self, html):
        super().__init__()
        self.found, self.reading, self.select = [], False, None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self.reading = (attrs.get('method') or 'get').lower() == 'get' and not {'hx-post', 'onsubmit', '@submit.prevent'} & set(attrs)
        elif self.reading and tag in ('input', 'select') and attrs.get('name') and attrs.get('type') not in ('hidden', 'submit', 'file'):
            self.found.append({'name': attrs['name'], 'tag': tag, 'type': attrs.get('type', 'text'), 'value': attrs.get('value'), 'on': 'checked' in attrs, 'options': []})
            self.select = self.found[-1] if tag == 'select' else None
        elif tag == 'option' and self.select:
            self.select['options'].append((attrs.get('value', ''), 'selected' in attrs))

    def handle_endtag(self, tag):
        if tag == 'form':
            self.reading = False
        elif tag == 'select':
            self.select = None


class FilterTests(CRMTestCase):
    make = Records.make

    def test_every_filter_keeps_its_value(self):
        self.make(self.tenant, self.hvac, self.seller, self.engineer)
        self.client.force_login(self.boss)
        checked = 0
        for name in dict.fromkeys(item.url_name for item in (*iter_pages(ADMIN_NAV), *SHORTCUTS)):
            try:
                url = reverse(name)
            except NoReverseMatch:
                continue
            page = self.client.get(url)
            if page.status_code != 200 or page.streaming:
                continue
            for field in Fields(page.content.decode()).found:
                choices = [value for value, _ in field['options'] if value]
                if (name, field['name']) in TOGETHER or field['tag'] == 'select' and not choices:
                    continue
                value = choices[-1] if choices else field['value'] or 'on' if field['type'] in ('checkbox', 'radio') else SAMPLES.get(field['type'], TEXT)
                with self.subTest(page=name, field=field['name'], value=value):
                    answer = self.client.get(url, {field['name']: value})
                    self.assertEqual(answer.status_code, 200)
                    shown = [item for item in Fields(answer.content.decode()).found if item['name'] == field['name']]
                    self.assertTrue(any((value, True) in item['options'] or item['on'] or item['value'] == value for item in shown), shown)
                    checked += 1
        self.assertGreater(checked, 40)

    def test_dates_of_a_report(self):
        self.client.force_login(self.boss)
        for name, asked in (('crm:reports', {'period': 'custom', 'from': '2026-11-03', 'to': '2026-11-20'}),
                            ('admin_panel:dashboard', {'widget': 'attendance_analytics', 'range': 'custom', 'start_date': '2026-11-03', 'end_date': '2026-11-20'})):
            html = self.client.get(reverse(name), asked).content.decode()
            for value in ('2026-11-03', '2026-11-20'):
                self.assertIn(f'value="{value}"', html, name)


class SelectTests(SimpleTestCase):
    def render(self, options, **context):
        return Template(CottonCompiler().process('<c-select name="x" value="{{ value }}">' + options + '</c-select>')).render(Context(context))

    def test_the_value_is_selected(self):
        html = self.render('<option value="">All</option><option value="1">One</option><option value="a &amp; b">Two</option>', value='a & b')
        self.assertIn('<option value="a &amp; b" selected>', html)
        self.assertEqual(html.count(' selected'), 1)

    def test_an_option_the_page_selected_itself_stays(self):
        html = self.render('<option value="1" selected>One</option><option value="2">Two</option>', value='2')
        self.assertIn('<option value="1" selected>', html)
        self.assertNotIn('value="2" selected', html)

    def test_nothing_is_selected_without_a_value(self):
        self.assertNotIn(' selected', self.render('<option value="">All</option><option value="1">One</option>', value=''))

    def test_text_that_is_not_html_stays_escaped(self):
        from apps.accounts.templatetags.ui_tags import choose
        for value in ('', '1'):
            self.assertNotIn('<option', choose('<option value="1">', value))
