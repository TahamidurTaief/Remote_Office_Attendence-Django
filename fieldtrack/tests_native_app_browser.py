"""The page side of the Android app (static/js/native_app.js), with a stand-in for AppBridge.java that writes down what it is asked.

The real thing runs in app/src/androidTest on emulators.
"""
import base64
import json

from django.urls import reverse

from fieldtrack.tests_navigation_browser import ADMIN_WALK, STAFF_WALK, VISIT, BrowserTests
from fieldtrack.tests_phone_browser import WEBVIEW, WEBVIEW_AGENT

APP = WEBVIEW + """;(() => {
  const calls = window.calls = [], note = (name, answer) => (...values) => { calls.push([name, ...values]); return answer; };
  window.AndroidApp = { signedIn: note('signedIn'), pushToken: note('pushToken', ''), permissionState: note('permissionState', 'ask'), openSettings: note('openSettings'),
    allowPull: note('allowPull'), haptic: note('haptic'), print: note('print'), saveStart: note('saveStart', 'file'), saveChunk: note('saveChunk', true),
    saveEnd: note('saveEnd', true), showNews: note('showNews') };
})()"""
SAVE = """(name) => { const link = document.createElement('a'); link.href = URL.createObjectURL(new Blob(['a'.repeat(400000) + 'end'], {type: 'text/csv'}));
  link.download = name; document.body.append(link); link.click(); link.remove(); URL.revokeObjectURL(link.href); }"""


class NativeAppTests(BrowserTests):
    def app(self, user):
        device = {key: value for key, value in self.playwright.devices['Pixel 7'].items() if key != 'default_browser_type'}
        page = self.sign_in(user, **{**device, 'user_agent': WEBVIEW_AGENT})
        self.context.add_init_script(APP)
        return page

    def calls(self, page, name):
        return [values for called, *values in page.evaluate('calls') if called == name]

    def back(self, page):
        return json.loads(page.evaluate('ftApp.back()'))

    def pull(self, page, selector):
        page.evaluate("""(selector) => { const target = document.querySelector(selector), touch = new Touch({identifier: 1, target, clientX: 9, clientY: 9});
          target.dispatchEvent(new TouchEvent('touchstart', {bubbles: true, touches: [touch]})); }""", selector)
        return self.calls(page, 'allowPull')[-1][0]

    def test_no_page_looks_as_if_a_dialog_were_open(self):
        """Something invisible that counts as a dialog would swallow the back button and stop pulling."""
        for user, walk, home in ((self.staff.user, STAFF_WALK, 'staff:home'), (self.boss, ADMIN_WALK, 'admin_panel:dashboard')):
            page = self.app(user)
            self.open(page, home)
            for name in walk:
                page.evaluate(VISIT, reverse(name))
                answer = self.back(page)
                self.assertFalse(answer['closed'], name)
                self.assertEqual(answer['atHome'], name == home, name)
                self.assertTrue(self.pull(page, '#ft-main-content'), name)
            self.assertEqual(self.problems, [])

    def test_back_closes_a_dialog_first(self):
        page = self.app(self.boss)
        self.open(page, 'crm:lead_list')
        page.evaluate("""() => { const box = document.createElement('div'); box.setAttribute('role', 'dialog'); box.className = 'fixed inset-0'; box.id = 'box';
          box.innerHTML = '<button aria-label="Close">x</button>'; box.firstChild.onclick = () => box.remove(); document.body.append(box); }""")
        self.assertFalse(self.pull(page, '#ft-main-content'))
        self.assertTrue(self.back(page)['closed'])
        page.wait_for_selector('#box', state='detached')
        self.assertFalse(self.back(page)['closed'])

    def test_a_dialog_that_stays_does_not_hold_the_back_button(self):
        page = self.app(self.staff.user)
        self.open(page, 'staff:home')
        page.evaluate("""() => { const box = document.createElement('div'); box.setAttribute('role', 'dialog'); box.className = 'fixed inset-0'; document.body.append(box); }""")
        self.assertTrue(self.back(page)['closed'])
        page.wait_for_timeout(900)
        self.assertFalse(self.back(page)['closed'])

    def test_pulling_only_from_the_very_top(self):
        page = self.app(self.staff.user)
        self.open(page, 'staff:home')
        page.evaluate("""() => { const list = document.createElement('div'); list.id = 'list'; list.style = 'height:100px;overflow:auto';
          list.innerHTML = '<div id="inner" style="height:900px"></div>'; document.querySelector('#ft-main-content').prepend(list); }""")
        self.assertTrue(self.pull(page, '#inner'))
        page.evaluate("document.querySelector('#list').scrollTop = 50")
        self.assertFalse(self.pull(page, '#inner'))
        self.assertTrue(self.pull(page, '#ft-main-content'))

    def test_files_and_paper_go_through_the_app(self):
        page = self.app(self.boss)
        self.open(page, 'admin_panel:reports_daily')
        page.evaluate(SAVE, 'report.csv')
        page.wait_for_function("calls.some(([name]) => name === 'saveEnd')")
        self.assertEqual(self.calls(page, 'saveStart'), [['report.csv', 'text/csv']])
        pieces = self.calls(page, 'saveChunk')
        self.assertEqual(len(pieces), 2)
        self.assertEqual(b''.join(base64.b64decode(piece) for _, piece in pieces), b'a' * 400000 + b'end')
        self.assertEqual(self.calls(page, 'saveEnd'), [['file', True]])
        page.evaluate('window.print()')
        self.assertEqual(self.calls(page, 'print'), [[page.title()]])
        self.assertEqual(self.problems, [])

    def test_feel(self):
        page = self.app(self.staff.user)
        self.open(page, 'staff:home')
        select = "(selector) => getComputedStyle(document.querySelector(selector)).userSelect"
        self.assertEqual(page.evaluate(select, '#ft-main-content'), 'none')
        page.evaluate("document.querySelector('#ft-main-content').insertAdjacentHTML('beforeend', '<input id=field><p id=copy class=ft-selectable>x</p>')")
        self.assertEqual([page.evaluate(select, '#field'), page.evaluate(select, '#copy')], ['text', 'text'])
        menu = "(selector) => document.querySelector(selector).dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, cancelable: true}))"
        self.assertEqual([page.evaluate(menu, name) for name in ('#ft-main-content', '#field', '#copy')], [False, True, True])
        page.locator('#ft-mobile-bottom-nav [data-tab=attendance]').tap()
        page.wait_for_url('**/staff/attendance/**')
        self.assertEqual(len(self.calls(page, 'haptic')), 1)
        self.assertEqual(len(self.calls(page, 'signedIn')), 1)

    def test_a_browser_gets_nothing_of_this(self):
        page = self.sign_in(self.staff.user, width=390)
        self.open(page, 'staff:home')
        self.assertTrue(page.evaluate("!window.ftApp && !document.documentElement.classList.contains('ft-app')"))
