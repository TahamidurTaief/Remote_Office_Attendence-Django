"""Phones and the Android app. The app is a WebView: no second window, no print or share, files through the system chooser.

Chromium plays both phones. Firefox and WebKit are not part of this project's setup, so real Safari is not covered.
"""
import io
import re

from django.urls import reverse
from PIL import Image

from fieldtrack.tests_navigation_browser import ADMIN_WALK, STAFF_WALK, VISIT, BrowserTests

# What the app takes away from a page: window.open answers nothing, and a link to a new window opens in the same one.
WEBVIEW = """(() => {
  window.open = () => null;
  delete window.Notification; delete window.PushManager; navigator.share = undefined; window.print = undefined;
  document.addEventListener('click', (event) => event.target.closest?.('a[target=_blank]')?.removeAttribute('target'), true);
})()"""
WEBVIEW_AGENT = ('Mozilla/5.0 (Linux; Android 14; Pixel 7 Build/UQ1A.240105.004; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 '
                 'Chrome/120.0.6099.144 Mobile Safari/537.36 SigntechApp/2.2.0')
TOO_WIDE = """() => { const wide = document.documentElement.clientWidth; return document.documentElement.scrollWidth <= wide ? [] :
  [...document.querySelectorAll('#ft-main-area *')].filter((part) => part.getBoundingClientRect().right > wide + 1).slice(0, 5)
    .map((part) => part.tagName + '.' + part.className) }"""


class PhoneTests(BrowserTests):
    def phone(self, user, name, **options):
        device = {key: value for key, value in self.playwright.devices[name].items() if key != 'default_browser_type'}
        page = self.sign_in(user, **{**device, **options})
        self.assertTrue(page.evaluate("matchMedia('(pointer: coarse)').matches"))
        return page

    def app(self, user, **options):
        page = self.phone(user, 'Pixel 7', user_agent=WEBVIEW_AGENT, accept_downloads=True, **options)
        self.context.add_init_script(WEBVIEW)
        return page

    def test_pixel_7_admin(self):
        page = self.phone(self.boss, 'Pixel 7')
        self.open(page, ADMIN_WALK[0])
        self.walk(page, ADMIN_WALK, bar=False)

    def test_iphone_14_staff(self):
        page = self.phone(self.staff.user, 'iPhone 14')
        self.open(page, STAFF_WALK[0])
        self.walk(page, STAFF_WALK, bar=True)

    def test_turning_the_phone(self):
        page = self.phone(self.boss, 'iPhone 14')
        self.open(page, 'crm:lead_list')
        size = page.viewport_size
        for name in ('crm:lead_list', 'crm:pipeline', 'employees:employee_list', 'admin_panel:dashboard'):
            page.evaluate(VISIT, reverse(name))
            for turned in (True, False):
                page.set_viewport_size({'width': size['height'], 'height': size['width']} if turned else size)
                page.wait_for_timeout(120)
                self.assertEqual(page.evaluate(TOO_WIDE), [], (name, turned))
                self.assert_kept(page, name)
        self.assertEqual(self.problems, [])

    def test_the_app_moves_goes_back_and_does_not_pull_to_refresh(self):
        page = self.app(self.staff.user)
        self.open(page, 'staff:home')
        self.assertEqual(page.evaluate("getComputedStyle(document.documentElement).overscrollBehaviorY + getComputedStyle(document.body).overscrollBehaviorY"), 'nonenone')
        page.evaluate(VISIT, reverse('leave:staff_dashboard'))
        page.evaluate(VISIT, reverse('staff:profile'))
        for name in ('leave:staff_dashboard', 'staff:home'):
            page.evaluate('history.back()')  # what the back button of the phone does in the app
            page.wait_for_url(self.live_server_url + reverse(name))
            page.wait_for_function('() => ftNavigation.state.title === document.title')
            self.assert_kept(page, name)
        self.assertEqual(self.problems, [])

    def test_the_app_takes_a_picture_for_the_punch(self):
        page = self.app(self.staff.user)
        self.open(page, 'staff:check_in')
        self.assertEqual(page.evaluate("WebViewEnv.detect({userAgent: navigator.userAgent}).kind"), 'android_webview')
        picture = io.BytesIO()
        Image.effect_noise((1600, 1200), 50).convert('RGB').save(picture, 'JPEG')
        with page.expect_file_chooser() as chooser:
            page.locator('#step-photo-card').tap()
        self.assertEqual(chooser.value.element.get_attribute('capture'), 'user')
        chooser.value.set_files({'name': 'selfie.jpg', 'mimeType': 'image/jpeg', 'buffer': picture.getvalue()})
        page.wait_for_function("document.querySelector('#photo-preview-img')?.naturalWidth > 0")
        self.assertEqual(self.problems, [])

    def test_the_app_chooses_files_and_downloads_by_link(self):
        page = self.app(self.boss)
        self.open(page, 'crm:lead_list')
        with page.expect_download() as download:
            page.locator('a[href*="export=csv"]').first.dispatch_event('click')
        self.assertRegex(download.value.suggested_filename, r'leads-\d+\.csv')
        self.assert_kept(page)
        page.evaluate(VISIT, reverse('crm:quotation_detail', args=[self.records['quotation'].pk]))
        with page.expect_download() as download:
            page.locator('#ft-main-content a[href*="/pdf/"]').first.dispatch_event('click')
        self.assertTrue(download.value.suggested_filename.endswith('.pdf'))
        page.evaluate(VISIT, reverse('crm:import', args=['leads']))
        with page.expect_file_chooser() as chooser:
            page.locator('#file').tap()
        chooser.value.set_files({'name': 'leads.csv', 'mimeType': 'text/csv', 'buffer': b'Name,Phone\nRahim,01711999999\n'})
        page.locator('#ft-main-content form button').last.tap()
        page.wait_for_url(re.compile(r'/crm/import/leads/[0-9a-f-]+/'))
        self.assertEqual(self.problems, [])

    def test_the_app_on_a_slow_line_that_breaks(self):
        page = self.app(self.staff.user)
        self.open(page, 'staff:home')
        line = self.context.new_cdp_session(page)
        line.send('Network.enable')
        slow = {'offline': False, 'latency': 400, 'downloadThroughput': 400 * 1024 / 8, 'uploadThroughput': 400 * 1024 / 8}
        line.send('Network.emulateNetworkConditions', slow)
        page.locator('#ft-mobile-bottom-nav [data-tab=attendance]').tap()
        page.wait_for_selector('#ft-progress.is-on', state='attached')
        page.wait_for_url(re.compile('/staff/attendance/'))
        line.send('Network.emulateNetworkConditions', {**slow, 'offline': True})
        address = page.url
        page.locator('#ft-mobile-bottom-nav [data-tab=tasks]').tap()
        page.get_by_text('You are offline. This page stays open.').wait_for()
        self.assertEqual(page.url, address)
        line.send('Network.emulateNetworkConditions', slow)
        page.locator('#ft-mobile-bottom-nav [data-tab=tasks]').tap()
        page.wait_for_url(re.compile('tasks'))
        self.assert_kept(page)

    def test_the_next_person_on_the_phone_sees_nothing_of_the_one_before(self):
        """Payroll, settings, sign-ins, the log and customers must not come back with the Back button, from storage or from a cache."""
        page = self.app(self.boss, service_workers='allow')
        private = (reverse('payroll:payroll_run_list'), reverse('settings:company'), reverse('settings:security'), reverse('audit:trash_list'),
                   reverse('crm:contact_detail', args=[self.records['contact'].pk]))
        self.open(page, 'admin_panel:dashboard')
        for url in private:
            page.evaluate(VISIT, url)
        self.assertIn('karim@example.test', page.content())
        for url in (*private, reverse('accounts:security_settings')):
            answer = page.goto(url)  # opened from an address, not through the navigation
            self.assertIn('no-store', answer.headers['cache-control'])
        stored = """async () => { let all = JSON.stringify({...localStorage}) + JSON.stringify({...sessionStorage});
          for (const name of await caches.keys()) for (const request of await (await caches.open(name)).keys()) all += request.url + ' ' +
            (/\\.(woff2|png|jpg|js|css|json)/.test(request.url) ? '' : await (await (await caches.open(name)).match(request)).text());
          return all }"""
        page.goto(reverse('accounts:logout'))
        page.wait_for_url(re.compile('/login/'))
        text = page.evaluate(stored)
        for secret in ('boss@example.test', 'karim@example.test', '/payroll/', '/settings/'):
            self.assertNotIn(secret, text)
        entries = page.evaluate('history.length')
        session = self.session_for(self.staff.user)
        self.context.add_cookies([{'name': 'sessionid', 'value': session, 'url': self.live_server_url}])
        page.goto(reverse('staff:home'))
        for _ in range(entries):
            page.evaluate('() => { setTimeout(() => history.back()) }')
            page.wait_for_timeout(400)
            page.wait_for_load_state('networkidle')
            seen = page.content()
            for secret in ('boss@example.test', 'karim@example.test', '01711111112'):
                self.assertNotIn(secret, seen, page.url)
