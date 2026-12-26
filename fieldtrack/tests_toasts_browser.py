"""News on an open page, in a real browser: it shows without a reload, three at once, and waits while nobody looks."""
import time
from unittest import skipIf

from django.test import override_settings

from apps.notifications.models import Notification
from fieldtrack.tests_navigation_browser import BrowserTests, sync_playwright

TOASTS = '[x-data="ftToasts"] .pointer-events-auto'
HIDE = """window.__away = false;
Object.defineProperty(document, 'hidden', { get: () => window.__away });
window.__look = (seen) => { window.__away = !seen; document.dispatchEvent(new Event('visibilitychange')); };"""


@skipIf(sync_playwright is None, 'playwright is not installed')
@override_settings(CACHE_IS_SHARED=True)
class ToastTests(BrowserTests):
    def setUp(self):
        super().setUp()
        Notification.objects.all().delete()
        self.user = self.seller.user

    def visit(self, clock=False):
        page = self.sign_in(self.user)
        if clock:
            page.clock.install()
        self.context.add_init_script(HIDE)
        self.answers = []
        page.on('response', lambda answer: self.answers.append(answer) if '/notifications/feed/' in answer.url else None)
        self.open(page, 'crm:overview')
        self.until(page, lambda: self.answers)
        return page

    def until(self, page, true):
        end = time.monotonic() + 15
        while not true():
            self.assertLess(time.monotonic(), end)
            page.wait_for_timeout(100)

    def tell(self, count=1, **values):
        Notification.objects.bulk_create([Notification(**{
            'recipient': self.user, 'notif_type': 'task_updated', 'title': 'T', 'message': f'News {number}', **values}) for number in range(1, count + 1)])

    def test_news_shows_without_a_reload_and_never_ones_own(self):
        page = self.visit()
        self.tell(actor=self.user, message='My own work')
        self.tell(message='<b>From somebody</b> else')
        page.locator(TOASTS).first.wait_for(timeout=13000)
        self.assertEqual([text.strip() for text in page.locator(TOASTS).all_inner_texts()], ['<b>From somebody</b> else'])
        seen = len(self.answers)
        self.until(page, lambda: len(self.answers) > seen)
        self.assertTrue(self.answers[-1].json()['unchanged'])
        self.assertEqual(self.problems, [])

    def test_many_are_counted_and_errors_stay_readable(self):
        page = self.visit()
        self.tell(6)
        page.get_by_text('4 more notifications').wait_for(timeout=13000)
        self.assertEqual([text.strip() for text in page.locator(TOASTS).all_inner_texts()], ['News 1', 'News 2', '4 more notifications'])
        page.evaluate("showToast('Not saved', 'error')")
        page.get_by_text('Not saved').wait_for()
        self.assertEqual([text.strip() for text in page.locator(TOASTS).all_inner_texts()], ['News 1', '5 more notifications', 'Not saved'])
        page.get_by_text('5 more notifications').click()
        page.wait_for_url('**/notifications/')
        self.assertEqual(self.problems, [])

    def test_news_waits_until_somebody_looks(self):
        page = self.visit(clock=True)
        page.evaluate('__look(false)')
        self.tell(message='While away')
        page.clock.run_for(60_000)
        page.wait_for_timeout(300)
        self.assertEqual(len(self.answers), 1)  # a hidden page asks every two minutes
        for _ in range(15):  # in steps, so that the answer is there before the question times out on this fast clock
            page.clock.run_for(5_000)
            page.wait_for_timeout(500)
            if len(self.answers) > 1:
                break
        self.assertEqual(len(self.answers), 2)
        page.wait_for_timeout(300)
        self.assertEqual([item['message'] for item in self.answers[1].json()['notifications']], ['While away'])
        self.assertEqual(page.locator(TOASTS).count(), 0)
        page.evaluate('__look(true)')
        page.clock.run_for(100)
        page.get_by_text('While away').wait_for(timeout=3000)
        self.assertEqual(self.problems, [])
