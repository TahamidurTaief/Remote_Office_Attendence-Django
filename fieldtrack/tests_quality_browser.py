"""What a person notices in the pages: the caret while typing, questions before a deletion, room on the screen, controls big enough to touch."""
import re
import time
from datetime import timedelta
from unittest import skipIf

from django.urls import reverse
from django.utils import timezone

from apps.attendance.models import Attendance
from apps.branches.models import Holiday
from apps.employees.models import EmployeeProfile
from fieldtrack.tests_navigation_browser import ADMIN_WALK, STAFF_WALK, VISIT, BrowserTests, sync_playwright

LISTS = (('crm:lead_list', 'q'), ('crm:account_list', 'q'), ('employees:employee_list', 'search'), ('projects:project_list', 'search'), ('audit:trash_list', 'q'))
FOCUS = "[document.activeElement === window.__field, document.activeElement.value, document.activeElement.selectionStart]"
# Elements that stick out of the page, and controls under 44 px that nothing makes larger. A title link covers its whole row.
LAYOUT = r"""(phone) => {
  const width = document.documentElement.clientWidth, wide = document.documentElement.scrollWidth - width, small = [];
  if (phone) for (const item of document.querySelectorAll('button, select, a.ft-btn, input:not([type=hidden], [type=checkbox], [type=radio], .sr-only)')) {
    const box = item.getBoundingClientRect(), grown = getComputedStyle(item, '::after');
    if (!box.width || !box.height || box.right <= 0 || box.left >= width || !item.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
    if (box.height < 43.5 && !(grown.position === 'absolute' && parseFloat(grown.height) >= 43.5)) small.push(`${item.className} ${Math.round(box.height)}`);
  }
  return [wide > 1 ? wide : 0, small];
}"""


@skipIf(sync_playwright is None, 'playwright is not installed')
class QualityTests(BrowserTests):
    maxDiff = None

    def test_typing_in_a_list_keeps_the_caret(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:overview')
        for name, field in LISTS:
            with self.subTest(list=name):
                page.evaluate(VISIT, reverse(name))
                box = page.locator(f'#ft-main-content input[name={field}]').first
                box.focus()
                page.evaluate('window.__field = document.activeElement')
                box.press_sequentially('abce', delay=20)
                page.wait_for_url(re.compile(f'{field}=abce'))
                page.wait_for_function("!document.querySelector('[data-ft-results][aria-busy=true]')")
                self.assertEqual(page.evaluate(FOCUS), [True, 'abce', 4])
                box.press('ArrowLeft')
                box.press_sequentially('d')  # in the middle of the word
                page.wait_for_url(re.compile(f'{field}=abcde'))
                page.wait_for_function("!document.querySelector('[data-ft-results][aria-busy=true]')")
                self.assertEqual(page.evaluate(FOCUS), [True, 'abcde', 4])
        self.assertEqual(self.problems, [])

    def test_a_late_answer_to_an_older_search_is_dropped(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:lead_list')

        def slow(route):
            if route.request.url.endswith('q=Lead+01') or 'q=Lead+01&' in route.request.url:
                time.sleep(1.2)
            route.continue_()
        page.route(re.compile(r'/crm/leads/\?'), slow)
        box = page.locator('#ft-main-content input[name=q]').first
        box.fill('Lead 01')
        page.wait_for_timeout(600)  # the first question is on its way
        box.fill('Lead 02')
        page.wait_for_url(re.compile(r'q=Lead(\+|%20)02'))
        page.locator('#crm-list').get_by_text('Lead 02', exact=True).first.wait_for()
        page.wait_for_timeout(1500)
        self.assertEqual(page.locator('#crm-list').get_by_text('Lead 01', exact=True).count(), 0)
        self.assertRegex(page.url, r'q=Lead(\+|%20)02')

    def test_the_question_before_a_deletion(self):
        name = 'Day <b>one</b> & "two"'
        holiday = Holiday.objects.create(name=name, date=timezone.localdate() + timedelta(days=3))
        page = self.sign_in(self.boss)
        self.open(page, 'crm:overview')
        page.evaluate(VISIT, reverse('branches:holiday_list'))  # the content was swapped in
        delete = page.locator('form[data-confirm] button').first
        dialog = page.get_by_role('alertdialog')
        delete.click()
        dialog.wait_for()
        self.assertIn(name, dialog.inner_text())
        self.assertEqual(dialog.locator('b').count(), 0)
        self.assertEqual(page.evaluate('document.activeElement.innerText'), 'Cancel')
        for expected in ('Confirm', 'Cancel'):
            page.keyboard.press('Tab')
            self.assertEqual(page.evaluate('document.activeElement.innerText'), expected)
        page.keyboard.press('Enter')  # out of habit: that is Cancel
        dialog.wait_for(state='hidden')
        self.assertTrue(delete.evaluate('(item) => item === document.activeElement'))
        delete.click()
        dialog.wait_for()
        page.keyboard.press('Escape')
        dialog.wait_for(state='hidden')
        self.assertTrue(Holiday.objects.filter(pk=holiday.pk).exists())
        delete.click()
        dialog.get_by_role('button', name='Confirm').click()
        page.wait_for_function("!document.querySelector('#ft-main-content').innerText.includes('Day ')")
        self.assertFalse(Holiday.objects.filter(pk=holiday.pk).exists())
        self.assertEqual(self.problems, [])

    def test_a_forgotten_check_out_can_be_reported(self):
        day = timezone.localdate() - timedelta(days=1)
        punch = Attendance.objects.create(employee=EmployeeProfile.objects.get(user=self.staff.user), date=day, check_in_time=timezone.now() - timedelta(days=1), status='on_time')
        self.addCleanup(punch.delete)
        page = self.sign_in(self.staff.user, 390)
        self.open(page, 'staff:check_in')
        page.evaluate(f"openForgotCheckoutModal('{punch.pk}')")
        page.get_by_role('heading', name='Forgot Check-out Request').wait_for()
        self.assertEqual(page.locator('#forgot-checkout-att-id').input_value(), str(punch.pk))
        self.assertEqual(self.problems, [])

    def fits(self, user, names, widths, dark=False):
        for width in widths:
            page = self.sign_in(user, width, dark)
            self.open(page, names[0])
            for name in names:
                with self.subTest(page=name, width=width, dark=dark):
                    page.evaluate(VISIT, reverse(name))
                    page.wait_for_timeout(150)
                    self.assertEqual(page.evaluate(LAYOUT, width < 768), [0, []])
                    problems, self.problems[:] = list(self.problems), []
                    self.assertEqual(problems, [])

    def test_admin_pages_fit_a_phone(self):
        self.fits(self.boss, ADMIN_WALK, (360, 390))

    def test_admin_pages_fit_wider_screens(self):
        self.fits(self.boss, ADMIN_WALK, (768, 1024, 1280), dark=True)

    def test_staff_pages_fit_every_screen(self):
        self.fits(self.staff.user, STAFF_WALK, (360, 390, 768, 1280))

    def test_buttons_of_a_dialog_know_when_the_form_is_sent(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:overview')
        page.evaluate(VISIT, reverse('employees:employee_detail', args=[self.staff.pk]))
        page.get_by_role('button', name='Suspend Profile').click()
        page.locator('#employee-confirm-form').wait_for()
        send = page.locator('#modal-employee-confirm-modal button[type=submit]')
        page.route(re.compile('.*'), lambda route: None if route.request.method == 'POST' else route.continue_())  # the answer never comes
        page.locator('#employee-confirm-form input[name=suspension_start_date]').evaluate('(item) => { item.form.noValidate = true; }')
        send.click()
        page.wait_for_function("document.querySelector('#modal-employee-confirm-modal button[type=submit]').disabled")
        self.assertEqual(self.problems, [])

    def test_the_last_line_of_a_quotation_can_be_removed(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:quotation_add')
        page.locator('[data-line] input[data-name]').first.fill('Pump')
        page.get_by_role('button', name='Remove line 1').click()
        page.wait_for_function("document.activeElement.matches('[data-line] input[data-name]') && !document.activeElement.value")
        self.assertEqual(page.locator('[data-line]').count(), 1)
        self.assertEqual(self.problems, [])
