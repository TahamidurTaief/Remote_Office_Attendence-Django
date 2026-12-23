"""Text that people type must never become script.

Browsers decode HTML escapes inside attributes before they run them, so ``x-data="{ tab: '{{ value }}' }"``
is not protected by Django's normal escaping: the value needs ``|escapejs`` (or belongs in a ``data-`` attribute).
"""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import CustomUser
from apps.employees.models import Employee

SCRIPT_ATTRIBUTE = re.compile(r'''\s(?:@|:|x-|on)[\w:.\-]*="((?:\{\{.*?\}\}|\{%.*?%\}|[^"])*)"''', re.S)
QUOTED_VALUE = re.compile(r"'[^'{]*\{\{\s*([\w.]+(?:\|[^}]*)?)\s*\}\}")
# Values the program makes itself: identifiers, fixed choices and numbers.
SAFE = re.compile(r'escapejs|yesno|floatformat|\|date|\|length|csrf_token|_choices'
                  r'|(?:^|[._])(?:pk|id|uuid|count|index|total|status|size|variant|shell_type|counter0?|key|url|page|level|codename|date_str|pct)(?:\||$)'
                  r'|placeholder|active_condition|gross_salary|bank_limit|payment_mode|amount|secret_key|idle_timeout_minutes|duration|time\|')


class TemplateScriptTests(SimpleTestCase):
    def test_values_inside_script_attributes_are_escaped_for_script(self):
        problems = []
        for path in Path(settings.BASE_DIR, 'templates').rglob('*.html'):
            text = path.read_text()
            for attribute in SCRIPT_ATTRIBUTE.finditer(text):
                problems += [f'{path.name}:{text[:attribute.start()].count(chr(10)) + 1} {value}'
                             for value in QUOTED_VALUE.findall(attribute[1]) if not SAFE.search(value)]
        self.assertEqual(problems, [])

    def test_no_browser_dialogs_or_popups(self):
        """They look foreign, cannot name what they delete nicely, and pop-ups do not open inside the Android app."""
        found = re.compile(r'(?<![\w.])(?:window\.)?(?:alert|confirm)\(["\']|window\.open\(')
        self.assertEqual([path.name for path in Path(settings.BASE_DIR, 'templates').rglob('*.html') if found.search(path.read_text())], [])


class AddressBarTests(TestCase):
    def test_the_tab_in_the_address_cannot_run_script(self):
        admin = CustomUser.objects.create_superuser(email='tabs@example.com', password='x')
        person = Employee.objects.create(first_name='Amina', last_name='Khatun', employee_number='E-1')
        self.client.force_login(admin)
        page = self.client.get(reverse('employees:master_detail', args=[person.pk]), {'tab': "'+alert(1)+'"})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, r"tab: '\u0027+alert(1)+\u0027'")
