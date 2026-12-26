"""The dialog on the dashboards and the form, in a real browser."""
import os
from unittest import skipIf

from django.urls import reverse

from apps.employees.models import EmployeeProfile
from apps.notifications import outbox
from apps.notifications.models import Notification
from fieldtrack.tests_navigation_browser import VISIT, BrowserTests, sync_playwright

from . import services
from .models import Announcement

SHOTS = os.getenv('ANNOUNCEMENT_SHOTS')  # a folder for screenshots, for looking at the pages by hand


@skipIf(sync_playwright is None, 'playwright is not installed')
class AnnouncementBrowserTests(BrowserTests):
    def setUp(self):
        super().setUp()
        Announcement.objects.all().delete()
        Notification.objects.all().delete()

    def publish(self, title, body='Text', **values):
        item = Announcement.objects.create(tenant=self.tenant, author=self.boss, title=title, body=body, **values)
        services.submit(item, self.live_server_url)
        outbox.drain()
        return item

    def shot(self, page, name):
        if SHOTS:
            page.wait_for_timeout(400)
            page.screenshot(path=f'{SHOTS}/{name}.png')

    def fits(self, page):
        self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth - document.documentElement.clientWidth'), 0)

    def test_got_it_on_a_phone(self):
        long = '\n\n'.join(f'Paragraph {number} with quite a few words, so that the text has to scroll in the dialog.' for number in range(20))
        self.publish('Second', 'Short text')
        first = self.publish('Eid holiday', long, kind='notice', type='holiday', priority=3, effective_from='2026-05-27', effective_to='2026-05-29')
        page = self.sign_in(self.staff.user, width=390)
        self.open(page, 'staff:home')
        dialog = page.get_by_role('dialog', name='New for you')
        dialog.get_by_role('heading', name='Eid holiday').wait_for()
        button = dialog.get_by_role('button', name='Got it')
        self.assertLess(button.bounding_box()['y'], 844)  # without scrolling
        count = page.locator('[data-ft-count=announcements]').first
        self.assertEqual(count.inner_text(), '2')
        self.shot(page, 'dialog-phone')
        button.click()
        dialog.get_by_role('heading', name='Second').wait_for()
        self.assertEqual((count.inner_text(), first.receipts.filter(read_at__isnull=False).count()), ('1', 1))
        self.assertEqual(page.locator('[data-notif-badge]').first.text_content(), '1')
        button.click()
        dialog.wait_for(state='hidden')
        self.assertEqual(count.inner_text(), '0')
        self.shot(page, 'home-phone')
        page.evaluate(VISIT, reverse('announcements:board'))
        self.fits(page)
        self.shot(page, 'board-phone')
        page.evaluate(VISIT, first.get_absolute_url())
        page.get_by_text('You confirmed it').wait_for()
        self.fits(page)
        self.shot(page, 'detail-phone')
        self.assertEqual(self.problems, [])

    def test_closing_is_not_reading(self):
        self.publish('Later')
        page = self.sign_in(self.staff.user, width=390)
        self.open(page, 'staff:home')
        dialog = page.get_by_role('dialog', name='New for you')
        dialog.get_by_role('button', name='Close modal').click()
        dialog.wait_for(state='hidden')
        page.evaluate(VISIT, reverse('announcements:board'))
        page.evaluate(VISIT, reverse('staff:home'))
        dialog.get_by_role('heading', name='Later').wait_for()
        self.assertEqual(self.problems, [])

    def test_writing_and_reading_on_a_computer(self):
        page = self.sign_in(self.boss)
        self.open(page, 'announcements:board')
        page.get_by_role('link', name='Write', exact=True).click()
        page.wait_for_url('**/announcements/add/')
        kind = page.get_by_label('Type of notice')
        self.assertFalse(kind.is_visible())
        page.get_by_label('Kind').select_option('notice')
        kind.select_option('policy')
        page.get_by_label('Title').fill('New policy')
        page.get_by_label('Text').fill('Please read this.\nSee https://example.com/policy')
        page.get_by_label('Who gets it').select_option('branches')
        page.get_by_label('Dhaka').check()
        self.shot(page, 'form')
        page.get_by_label('Who gets it').select_option('people')
        page.get_by_role('button', name='Add Employee').click()
        page.locator('span', has_text='Staff Test (P-Staff)').first.click()
        self.shot(page, 'picker')
        page.keyboard.press('Escape')
        page.get_by_label('Who gets it').select_option('branches')
        page.get_by_role('button', name='Publish').click()
        page.get_by_role('heading', name='New policy').wait_for()
        outbox.drain()
        item = Announcement.objects.get()
        self.assertEqual((item.kind, item.type, item.audience), ('notice', 'policy', 'branches'))
        here = EmployeeProfile.objects.filter(branch=self.dhaka).count()
        self.assertEqual(item.receipts.count(), here)
        services.mark_read(item, self.staff.user)
        page.evaluate(VISIT, item.get_absolute_url())
        page.get_by_text(f'1 of {here} people').wait_for()
        self.fits(page)
        self.shot(page, 'detail-author')
        page.get_by_role('button', name=f'Remind the other {here - 1}').click()
        page.get_by_text('were reminded').first.wait_for()
        page.evaluate(VISIT, reverse('announcements:board') + '?tab=mine')
        page.get_by_text(f'1/{here}').wait_for()
        self.shot(page, 'board-author')
        self.assertEqual(self.problems, [])
