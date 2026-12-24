"""Pages without their shell: what the server sends to static/js/navigation.js."""
import json
import re

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from apps.crm.models import BusinessUnit
from apps.crm.tests.test_pages import Records
from fieldtrack.hx import hx

VISIT = {'HX-Request': 'true', 'HX-Target': 'ft-main-content', 'X-FT-Shell': 'admin'}


def state_of(response):
    return json.loads(re.search(r'<script id="ft-page-state" type="application/json">(.*?)</script>', response.content.decode(), re.S)[1])


class PartialPageTests(Records):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.boss)

    def visit(self, url, **headers):
        return self.client.get(url, headers={**VISIT, **headers})

    def test_the_same_address_gives_a_whole_page_or_only_its_content(self):
        url = reverse('crm:lead_list')
        whole, part = self.client.get(url), self.visit(url)
        html = part.content.decode()
        for mark in ('<!DOCTYPE', '<html', '<body', 'id="ft-sidebar"', 'ft-topbar', 'id="ft-main-content"', 'notification_poller.js'):
            self.assertContains(whole, mark)
            self.assertNotIn(mark, html)
        self.assertIn('Rahim', html)
        self.assertIn('id="crm-list"', html)
        self.assertLess(len(part.content), len(whole.content) / 2)
        self.assertEqual(part['X-FT-Page'], '1')
        self.assertNotIn('X-FT-Page', whole)

    def test_both_are_kept_apart_by_caches(self):
        url = reverse('crm:lead_list')
        for response in (self.client.get(url), self.visit(url)):
            for name in ('HX-Request', 'HX-Target', 'HX-History-Restore-Request'):
                self.assertIn(name, response['Vary'])
        self.assertEqual(self.visit(url)['Cache-Control'], 'private, no-store')
        self.assertIn('private', self.client.get(url)['Cache-Control'])

    def test_restoring_history_gets_the_whole_page(self):
        response = self.visit(reverse('crm:lead_list'), **{'HX-History-Restore-Request': 'true'})
        self.assertContains(response, '<!DOCTYPE')
        self.assertContains(response, 'id="ft-sidebar"')

    def test_state_names_the_page_and_its_place_in_the_menu(self):
        lead = self.records['lead']
        state = state_of(self.visit(lead.get_absolute_url()))
        self.assertIn('Rahim', state['title'])
        self.assertEqual((state['nav']['group'], state['nav']['key']), ('crm', 'crm_leads'))
        self.assertEqual(state['shell'], 'admin')
        self.assertIn('/audit/activity/', state['audit'])
        whole = self.client.get(lead.get_absolute_url())
        self.assertEqual(state_of(whole)['nav'], state['nav'])
        self.assertContains(whole, 'aria-current="page"')

    def test_badges_follow_the_page(self):
        cache.clear()
        before = state_of(self.visit('/crm/'))['badges']
        self.assertTrue(before)
        type(self.records['followup']).objects.update(status='done')
        cache.clear()
        self.assertNotEqual(state_of(self.visit('/crm/'))['badges'], before)

    def test_views_do_not_mistake_a_visit_for_their_own_fragment_requests(self):
        """Many views answer HX-Request with just their table."""
        for name in ('employees:employee_list', 'employees:department_list', 'audit:activity_list', 'audit:trash_list', 'leave:admin_dashboard'):
            with self.subTest(name):
                self.assertEqual(self.visit(reverse(name))['X-FT-Page'], '1')
        fragment = self.client.get(reverse('employees:department_list'), headers={'HX-Request': 'true', 'HX-Target': 'dept-table-container'})
        self.assertNotIn('X-FT-Page', fragment)

    def test_lists_do_not_get_the_shell_either(self):
        response = self.client.get(reverse('projects:project_list'), headers={'HX-Request': 'true', 'HX-Target': 'list-results'})
        self.assertContains(response, 'data-ft-results')
        self.assertNotContains(response, 'id="ft-sidebar"')

    def test_messages_arrive_once_and_are_data_not_script(self):
        self.client.post(reverse('crm:lead_delete', args=[self.records['lead'].pk]))
        ahead = self.visit('/crm/leads/', **{'X-FT-Prefetch': '1'})
        self.assertEqual(state_of(ahead)['messages'], [])
        texts = [item['text'] for item in state_of(self.visit('/crm/leads/'))['messages']]
        self.assertEqual(texts, ['Rahim is in the trash.'])
        self.assertEqual(state_of(self.visit('/crm/leads/'))['messages'], [])

    def test_text_in_the_state_cannot_leave_its_script_element(self):
        evil = '</script><script>alert(1)</script>'
        type(self.records['lead']).objects.update(name=evil)
        response = self.visit(self.records['lead'].get_absolute_url())
        self.assertNotContains(response, '<script>alert(1)')
        self.assertIn(evil, state_of(response)['title'])

    def test_saving_redirects_to_the_next_page_and_errors_come_back_in_place(self):
        url = reverse('crm:account_add')
        wrong = self.client.post(url, {'name': '', 'phone': '123'}, headers=VISIT)
        self.assertEqual(wrong['X-FT-Page'], '1')
        self.assertContains(wrong, 'aria-invalid="true"', status_code=wrong.status_code)
        self.assertContains(wrong, 'value="123"', status_code=wrong.status_code)
        saved = self.client.post(url, {'name': 'New customer', 'account_type': 'corporate', 'credit_status': 'ok', 'phone': '01711223344'}, headers=VISIT, follow=True)
        self.assertEqual(len(saved.redirect_chain), 1)
        self.assertEqual(state_of(saved)['heading'], 'New customer')

    def test_errors_are_shown_inside_the_shell(self):
        response = self.visit('/crm/leads/999999/')
        self.assertEqual((response.status_code, response['X-FT-Page']), (404, '1'))
        self.assertContains(response, 'Not found', status_code=404)
        self.assertNotContains(response, '<html', status_code=404)
        self.client.force_login(self.staff.user)
        refused = self.visit('/crm/leads/', **{'X-FT-Shell': 'staff'})
        self.assertContains(refused, 'No access', status_code=403)

    def test_a_crash_shows_the_panel_too(self):
        from unittest import mock
        self.client.raise_request_exception = False
        with mock.patch('apps.crm.views.leads.LeadList.get', side_effect=RuntimeError('secret detail')):
            response = self.visit('/crm/leads/')
        self.assertContains(response, 'Something went wrong', status_code=500)
        self.assertNotContains(response, 'secret detail', status_code=500)

    def test_an_ended_session_opens_the_sign_in_page_as_a_whole(self):
        self.client.logout()
        step = self.visit('/crm/leads/')
        self.assertEqual(step.status_code, 302)  # which the browser follows with the same headers
        response = self.visit(step['Location'])
        self.assertTrue(response['HX-Redirect'].startswith('/login/'))
        self.assertIn('next=/crm/leads/', response['HX-Redirect'])
        self.assertEqual(response.content, b'')

    def test_a_suspended_person_is_sent_out_too(self):
        type(self.seller).objects.filter(pk=self.seller.pk).update(is_suspended=True)
        self.client.force_login(self.seller.user)
        self.assertIn('/login/', self.visit('/crm/leads/')['Location'])

    def test_files_and_the_other_shell_need_a_whole_load(self):
        pdf = self.visit(reverse('crm:quotation_pdf', args=[self.records['quotation'].pk]))
        self.assertIn('/pdf/', pdf['HX-Redirect'])
        self.assertEqual(self.visit('/staff/home/')['HX-Redirect'], '/staff/home/')

    def test_other_sites_are_opened_by_the_browser(self):
        from fieldtrack.partials import PartialPageMiddleware
        request = RequestFactory().get('/x/', headers=VISIT)
        answer = HttpResponse(status=302, headers={'Location': 'https://accounts.google.com/o'})
        self.assertEqual(PartialPageMiddleware(lambda _: answer)(request)['HX-Redirect'], 'https://accounts.google.com/o')

    def test_rights_are_the_same(self):
        unit = BusinessUnit.objects.get(tenant=self.other_tenant, code='hvac')
        foreign = self.make(self.other_tenant, unit)
        for name in self.DETAILS:
            with self.subTest(name):
                response = self.visit(reverse(f'crm:{name}_detail', args=[foreign[name].pk]))
                self.assertEqual(response.status_code, 404)
                self.assertNotContains(response, 'Customer of Rival', status_code=404)
        self.assertNotContains(self.visit('/crm/accounts/'), 'Customer of Rival')


class ResponseHelperTests(SimpleTestCase):
    def test_events_and_headers(self):
        response = hx(toast='সংরক্ষিত', close_modal='edit', refresh=True, trigger={'x': {'a': 1}}, push_url='/a/')
        self.assertEqual(response.status_code, 204)
        self.assertEqual(json.loads(response['HX-Trigger']), {
            'x': {'a': 1}, 'ft:toast': {'message': 'সংরক্ষিত', 'type': 'success'}, 'ft:close-modal': {'id': 'edit'}, 'ft:refresh-list': {}})
        self.assertEqual(response['HX-Push-Url'], '/a/')
        self.assertEqual(hx(redirect_to='/b/')['HX-Redirect'], '/b/')
        page = HttpResponse('x')
        self.assertIs(hx(page), page)
        self.assertNotIn('HX-Trigger', page)


class StaffShellTests(TestCase):
    def test_the_tab_bar_belongs_to_the_shell(self):
        user = get_user_model().objects.create_user(email='tabs@example.test', password='x', role='staff')
        self.client.force_login(user)
        whole = self.client.get(reverse('accounts:security_settings'))
        self.assertEqual(whole.status_code, 200)
        self.assertEqual(whole.content.decode().count('id="ft-mobile-bottom-nav"'), 1 if state_of(whole)['shell'] == 'staff' else 0)
        self.assertFalse(list(get_messages(whole.wsgi_request)))
