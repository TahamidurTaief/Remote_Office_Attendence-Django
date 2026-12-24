"""The work of a sales team in a real browser: from a lead to a deal, refused moves, deleting and undoing, approval, roles."""
from unittest import skipIf

from django.urls import reverse

from apps.accounts.rbac_models import Role, RolePermission
from apps.crm.models import Lead, Opportunity, Quotation
from apps.crm.services import quotations
from fieldtrack.tests_navigation_browser import VISIT, BrowserTests, sync_playwright

# Every element that Tab reaches and that shows nothing when it has the focus.
FOCUS_SHOWN = """() => { const item = document.activeElement, style = getComputedStyle(item);
  return item === document.body || (style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0) || style.boxShadow !== 'none' ? '' : item.outerHTML.slice(0, 120); }"""


@skipIf(sync_playwright is None, 'playwright is not installed')
class CRMWorkTests(BrowserTests):
    def lead(self, name):
        return Lead.objects.create(tenant=self.tenant, unit=self.hvac, name=name, phone='+8801799999999', owner=self.seller)

    def show(self, page, record):
        page.evaluate(VISIT, record.get_absolute_url())

    def test_a_new_lead_becomes_a_deal(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:lead_list')
        page.evaluate(VISIT, reverse('crm:lead_add') + f'?unit={self.hvac.pk}')
        page.locator('#ft-main-content input[name=name]').fill('Browser lead')
        page.locator('#ft-main-content input[name=phone]').fill('01755555555')
        page.locator('#ft-main-content form[method=post] button[type=submit]').last.click()
        page.get_by_role('button', name='Make it a deal').wait_for()
        lead = Lead.objects.get(name='Browser lead')
        page.get_by_role('button', name='Make it a deal').click()
        page.get_by_role('button', name='Create the deal').click()
        page.wait_for_url('**/crm/deals/**')
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'converted')
        self.assertTrue(Opportunity.objects.filter(lead=lead).exists())
        self.assertEqual(self.problems, [])

    def test_a_lead_is_closed_as_lost_with_a_reason(self):
        lead = self.lead('Lost in browser')
        page = self.sign_in(self.boss)
        self.open(page, 'crm:lead_list')
        self.show(page, lead)
        page.get_by_role('button', name='More actions').click()
        page.get_by_role('button', name='Close as lost').click()
        reason = page.locator('select[name=reason]')
        reason.wait_for()
        reason.select_option(index=1)
        page.get_by_role('button', name='Close the lead').click()
        page.locator('#ft-main-content').get_by_text('Lost', exact=True).first.wait_for()
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'lost')
        self.assertTrue(lead.lost_reason_id)
        self.assertEqual(self.problems, [])

    def test_a_refused_move_puts_the_card_back_and_says_what_is_missing(self):
        deal = self.records['opportunity']
        deal.refresh_from_db()
        goal = self.hvac.stages.exclude(pk=deal.stage_id).filter(is_won=False, is_lost=False).last()
        before, kept = deal.stage_id, goal.required_fields
        goal.required_fields = ['next_step']
        goal.save(update_fields=['required_fields'])
        self.addCleanup(lambda: type(goal).objects.filter(pk=goal.pk).update(required_fields=kept))
        page = self.sign_in(self.boss)
        self.open(page, 'crm:pipeline')
        page.locator(f'[data-deal="{deal.pk}"]').drag_to(page.locator(f'[data-stage="{goal.pk}"]'))
        page.get_by_text('Next step', exact=False).first.wait_for()
        page.locator(f'[data-stage="{before}"] [data-deal="{deal.pk}"]').wait_for()
        deal.refresh_from_db()
        self.assertEqual(deal.stage_id, before)

    def test_a_deleted_lead_comes_back_with_undo(self):
        lead = self.lead('Undo in browser')
        page = self.sign_in(self.boss)
        self.open(page, 'crm:lead_list')
        self.show(page, lead)
        page.get_by_role('button', name='More actions').click()
        page.get_by_role('button', name='Move to trash').click()
        page.get_by_role('dialog').get_by_role('button', name='Move to trash').click()
        page.get_by_role('button', name='Undo').click()
        page.wait_for_function("!document.body.innerText.includes('was deleted.')")
        lead.refresh_from_db()
        self.assertFalse(lead.is_trashed)
        self.assertEqual(self.problems, [])

    def test_a_large_discount_is_approved_and_the_pdf_is_a_file(self):
        quote = quotations.create(self.tenant, unit=self.hvac, account=self.records['account'], actor=self.seller.user, owner=self.seller,
                                  subject='Discount', lines=[self.line(1, 1000, discount=60)])
        page = self.sign_in(self.boss)
        self.open(page, 'crm:quotation_list')
        self.show(page, quote)
        page.get_by_role('button', name='Ask for approval').click()
        page.get_by_role('button', name='Approve', exact=True).click()
        page.get_by_role('button', name='Send to customer').wait_for()
        quote.refresh_from_db()
        self.assertEqual(quote.status, Quotation.APPROVED)
        with page.expect_download() as download:
            page.get_by_role('link', name='PDF').click()
        self.assertEqual(download.value.path().read_bytes()[:5], b'%PDF-')
        self.assertEqual(self.problems, [])

    def test_a_role_is_copied_with_its_permissions(self):
        role = Role.objects.filter(role_permissions__isnull=False).distinct().first()
        page = self.sign_in(self.boss)
        self.open(page, 'admin_panel:role_list')
        page.evaluate(VISIT, reverse('admin_panel:role_create') + f'?copy={role.pk}')
        page.locator('#id_name').fill('Copied in browser')
        page.locator('#ft-main-content form[method=POST i] button[type=submit]').last.click()
        page.wait_for_url('**/matrix/**')
        copy = Role.objects.get(name='Copied in browser')
        granted = lambda item: set(RolePermission.objects.filter(role=item).values_list('permission_id', flat=True))
        self.assertEqual(granted(copy), granted(role))
        self.assertTrue(granted(copy))
        self.assertEqual(self.problems, [])

    def test_the_focus_can_be_seen(self):
        page = self.sign_in(self.boss)
        for name in ('admin_panel:dashboard', 'crm:lead_list', 'settings:company'):
            self.open(page, name)
            hidden = set()
            for _ in range(45):
                page.keyboard.press('Tab')
                hidden.add(page.evaluate(FOCUS_SHOWN))
            with self.subTest(page=name):
                self.assertEqual(hidden - {''}, set())
