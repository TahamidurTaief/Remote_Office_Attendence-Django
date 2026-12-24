"""Text typed by people, shown on real pages: it must stay text in HTML, in script attributes and inside scripts."""
import re
from html.parser import HTMLParser
from pathlib import Path

from django.conf import settings
from django.template import engines
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django_cotton.compiler_regex import CottonCompiler

from apps.accounts.models import CustomUser
from apps.audit.models import TrashEntry
from apps.branches.models import Branch
from apps.crm.models import Account, Contact, Lead, Opportunity, Product, Quotation, ServiceTicket
from apps.crm.tests.test_pages import Records
from apps.employees.models import Department, Employee, EmployeeProfile
from apps.projects.models import Project, ProjectType

PAYLOAD = '"><svg onload=ft(1)></script><script>ft(2)</script>\'-ft(3)-\'"-ft(4)-"'
SCRIPT_ATTRIBUTE = re.compile(r'^(?:@|:|x-|on|hx-on|hx-vals)')


def outside_strings(code):
    """``code`` without the contents of its string literals."""
    kept, quote, index = [], '', 0
    while index < len(code):
        char = code[index]
        if quote:
            if char == '\\':
                index += 1
            elif char == quote:
                quote = ''
        elif char in '\'"`':
            quote = char
        else:
            kept.append(char)
        index += 1
    return ''.join(kept)


class Finder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.problems, self.kind = [], None

    def handle_starttag(self, tag, attrs):
        self.kind = dict(attrs).get('type', 'script') if tag == 'script' else None
        for name, value in attrs:
            if value and 'ft(' in value and SCRIPT_ATTRIBUTE.match(name) and 'ft(' in outside_strings(value):
                self.problems.append(f'<{tag} {name}> runs it: {value[:160]}')
            if name.startswith('-ft') or 'ft(' in name:
                self.problems.append(f'<{tag}> has the attribute {name}')

    handle_startendtag = handle_starttag

    def handle_endtag(self, tag):
        self.kind = None

    def handle_data(self, data):
        if self.kind and 'json' not in self.kind:
            self.problems += [f'script runs it: {line.strip()[:160]}' for line in data.splitlines()
                              if 'ft(' in line and re.search(r'(?<![\w.])ft\(', outside_strings(line))]


def compiled(source):
    """A template made of components; from_string alone leaves <c-...> tags as they are."""
    return engines['django'].from_string(CottonCompiler().process(source))


def problems_in(html):
    finder = Finder()
    finder.feed(html)
    return finder.problems


class FinderTests(SimpleTestCase):
    def test_it_sees_what_a_browser_would_run(self):
        for html in (f'<a title="{PAYLOAD}">', f'<p>{PAYLOAD}</p>', '<p x-data="{ a: \'&#x27;-ft(3)-&#x27;\' }">', "<script>let a = ''-ft(3)-'';</script>"):
            self.assertTrue(problems_in(html), html)
        for html in ('<p x-data="{ a: \'\\u0027-ft(3)-\\u0027\' }">', '<script type="application/json">"\'-ft(3)-\'"</script>',
                     '<p title="&quot;&gt;&lt;svg onload=ft(1)&gt;">&#x27;-ft(3)-&#x27;</p>'):
            self.assertEqual(problems_in(html), [], html)

    def test_components_escape_attributes_they_pass_through(self):
        template = compiled(
            '<c-button title="{{ text }}" x-on:click="open()" label="{{ text }}"></c-button><c-button href="/x" data-name="{{ text }}">{{ text }}</c-button>'
            '<c-page-container data-name="{{ text }}">{{ text }}</c-page-container><c-password-input name="p" data-name="{{ text }}"></c-password-input>'
            '<c-badge label="{{ text }}"></c-badge>')
        html = template.render({'text': PAYLOAD})
        self.assertEqual(problems_in(html), [])
        self.assertIn('ft(1)', html)


class EchoTests(Records):
    def setUp(self):
        super().setUp()
        text = PAYLOAD
        for model, fields in ((Lead, ('name', 'company', 'city', 'requirement')), (Account, ('name', 'city', 'address')), (Contact, ('name',)),
                              (Opportunity, ('name', 'next_step')), (Quotation, ('subject', 'terms')), (ServiceTicket, ('title',)), (Product, ('name',))):
            limits = {field: model._meta.get_field(field).max_length or 500 for field in fields}
            model.objects.update(**{field: text[:limit] for field, limit in limits.items()})
        limit = Employee._meta.get_field('first_name').max_length
        Employee.objects.filter(pk=self.seller.pk).update(first_name=text[:limit], last_name=text[:limit])
        EmployeeProfile.objects.filter(master_employee=self.seller).update(full_name=text)
        Department.objects.create(name=text[:Department._meta.get_field('name').max_length], code='XSS')
        self.project = Project.objects.create(name=text, client_name=text, location=text, project_type=ProjectType.objects.create(name=text),
                                              start_date='2026-01-01')
        Branch.objects.filter(pk=self.dhaka.pk).update(name=text)
        TrashEntry.objects.create(object_type='Lead', object_id='1', object_label=text, module='crm', deleted_by=self.boss)
        CustomUser.objects.filter(pk=self.staff.user_id).update(email='a@example.test')
        self.client.force_login(self.boss)

    def check(self, url, response, status=200):
        self.assertEqual(response.status_code, status, url)
        html = response.content.decode()
        self.assertEqual(problems_in(html), [], url)
        return html

    def test_stored_text_on_lists_and_details(self):
        urls = [reverse(f'crm:{name}') for name in ('overview', 'lead_list', 'pipeline', 'account_list', 'contact_list', 'quotation_list', 'contract_list',
                                                    'ticket_list', 'service', 'followups', 'activities', 'product_list', 'reports')]
        urls += [reverse(f'crm:{name}_{page}', args=[self.records[name].pk]) for name in self.DETAILS for page in ('detail', 'edit')]
        urls += [reverse('audit:trash_list'), reverse('employees:master_list'), reverse('employees:master_detail', args=[self.seller.pk]),
                 reverse('employees:department_list'), reverse('projects:project_list'), reverse('projects:project_detail', args=[self.project.pk]),
                 reverse('projects:global_task_list'), '/branches/', '/admin-panel/dashboard/']
        shown = 0
        for url in urls:
            with self.subTest(url):
                shown += 'ft(' in self.check(url, self.client.get(url))
        self.assertGreater(shown, len(urls) * 2 // 3, 'the payload has to be on the pages, or this proves nothing')

    def test_searches_and_tabs_echo_the_address(self):
        names = ['crm:lead_list', 'crm:account_list', 'crm:contact_list', 'crm:quotation_list', 'crm:contract_list', 'crm:ticket_list', 'crm:product_list',
                 'crm:pipeline', 'crm:followups', 'crm:activities', 'employees:master_list', 'employees:department_list', 'audit:trash_list',
                 'projects:project_list', 'projects:global_task_list', 'expense:admin_expense_list', 'leave:admin_dashboard', 'admin_panel:reports_daily']
        for name in names:
            for field in ('q', 'search', 'tab', 'status', 'sort', 'start_date', 'date', 'city', 'page'):
                with self.subTest(page=name, field=field):
                    response = self.client.get(reverse(name), {field: PAYLOAD})
                    self.assertLess(response.status_code, 500)
                    self.assertEqual(problems_in(response.content.decode()), [])

    def test_refused_forms_show_what_was_typed(self):
        for name, fields in (('crm:lead_add', {'name': PAYLOAD, 'phone': PAYLOAD, 'company': PAYLOAD}), ('crm:account_add', {'phone': PAYLOAD, 'website': PAYLOAD}),
                             ('crm:contact_add', {'email': PAYLOAD, 'name': PAYLOAD}), ('crm:opportunity_add', {'name': PAYLOAD, 'amount': PAYLOAD}),
                             ('crm:ticket_add', {'title': PAYLOAD}), ('crm:product_add', {'name': PAYLOAD, 'sku': PAYLOAD}),
                             ('employees:master_create', {'first_name': PAYLOAD, 'phone': PAYLOAD, 'email': PAYLOAD}), ('settings:company', {'company_name': PAYLOAD, 'website': PAYLOAD})):
            with self.subTest(name):
                response = self.client.post(reverse(name), fields)
                self.assertIn(response.status_code, (200, 422))
                self.assertEqual(problems_in(response.content.decode()), [])


class TemplateSourceTests(SimpleTestCase):
    """What the page tests cannot reach: every template and view, read as text."""
    INLINE = re.compile(r'<script(?![^>]*(?:json|\bsrc=))[^>]*>(.*?)</script>', re.S)
    VALUE = re.compile(r'\{\{\s*([^}]+?)\s*\}\}')
    # Escaped for script, or made by the program: identifiers, numbers, dates, fixed choices and addresses.
    SAFE = re.compile(r'escapejs|json_script|yesno|floatformat|unlocalize|\|(?:date|time|length)\b|csrf_token|\|(?:default|default_if_none):0$'
                      r'|(?:^|[._])(?:pk|id|uuid|count|counter0?|total|url|status|year|month|id_for_label|present|late|hour)(?:\||$)')

    def test_values_inside_scripts_are_escaped_for_script(self):
        problems = []
        for path in Path(settings.BASE_DIR, 'templates').rglob('*.html'):
            text = path.read_text(encoding='utf-8')
            for script in self.INLINE.finditer(text):
                problems += [f'{path.name}: {value}' for value in self.VALUE.findall(script[1]) if not self.SAFE.search(value)]
        self.assertEqual(problems, [])

    def test_escaping_is_switched_off_only_where_checked(self):
        """|safe on {{ attrs }}: django-cotton hands over attributes that are already escaped (see FinderTests)."""
        allowed = {'templates/cotton/button.html', 'templates/cotton/page-container.html', 'templates/cotton/password-input.html',
                   'apps/crm/forms.py',  # a rendered widget template
                   'apps/accounts/templatetags/ui_tags.py'}  # adds the word "selected" to options that are escaped first (tests_filters)
        found = set()
        for folder, pattern in (('templates', '*.html'), ('apps', '*.py'), ('fieldtrack', '*.py')):
            for path in Path(settings.BASE_DIR, folder).rglob(pattern):
                name = path.relative_to(settings.BASE_DIR).as_posix()
                if 'tests' in name:
                    continue
                source = path.read_text(encoding='utf-8')
                if re.search(r'\|\s*safe\b|mark_safe\(|autoescape off|SafeString\(', source):
                    found.add(name)
                    self.assertEqual(re.findall(r'\{\{(?!\s*attrs)[^}]*\|\s*safe\b', source), [], name)
        self.assertEqual(found - allowed, set())


class PolicyHeaderTests(SimpleTestCase):
    def headers(self):
        response = self.client.get('/login/')
        return response.headers.get('Content-Security-Policy', ''), response.headers.get('Content-Security-Policy-Report-Only', '')

    databases = '__all__'

    def test_enforced_and_report_only(self):
        enforced, report = self.headers()
        for part in ("default-src 'self'", "object-src 'none'", "base-uri 'self'", "frame-ancestors 'none'", "form-action 'self'"):
            self.assertIn(part, enforced)
        self.assertNotIn("'unsafe-inline'", report.split('script-src')[1])
        for policy in (enforced, report):
            self.assertNotRegex(policy.split('script-src')[1], r'https?:|\*|data:')

    @override_settings(CSP_REPORT_ONLY_STRICT=False)
    def test_the_report_can_be_switched_off_but_not_the_policy(self):
        enforced, report = self.headers()
        self.assertTrue(enforced)
        self.assertEqual(report, '')


class BadgeTests(SimpleTestCase):
    def test_nothing_new_shows_no_number(self):
        for value in (0, '0', ''):
            with self.subTest(value):
                html = compiled('<c-notification-panel title="x" unread_count="{{ n }}"></c-notification-panel>').render({'n': value})
                self.assertNotRegex(html, r'\d* unread')
        self.assertIn('3 unread', compiled('<c-notification-panel title="x" unread_count="3"></c-notification-panel>').render({}))

    def test_no_template_invents_a_number(self):
        for path in Path(settings.BASE_DIR, 'templates').rglob('*.html'):
            self.assertNotRegex(path.read_text(encoding='utf-8'), r'\{\{\s*unread_\w+\|default:', path.name)
