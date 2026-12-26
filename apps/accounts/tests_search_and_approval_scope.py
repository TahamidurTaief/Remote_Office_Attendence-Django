"""Search results and attendance request approvals stay inside the data scope of the permission."""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Permission, UserPermissionOverride
from apps.accounts.tests_admin_data_scope import ScopeTestCase
from apps.attendance.models import Attendance, AttendanceCorrectionRequest, ForgotCheckoutRequest, OvertimeRequest
from apps.employees.models import Asset, AssetAssignment
from apps.payroll.models import EmployeePayrollCalculation, PayrollRun
from apps.projects.models import Project, ProjectTask, ProjectType


class RightsMixin:
    def grant(self, person, codename, scope):
        UserPermissionOverride.objects.update_or_create(
            user=person.user, permission=Permission.objects.get(codename=codename), defaults={'is_granted': True, 'data_scope': scope})

    def revoke(self, person, codename):
        UserPermissionOverride.objects.update_or_create(
            user=person.user, permission=Permission.objects.get(codename=codename), defaults={'is_granted': False})


class SearchTestCase(RightsMixin, ScopeTestCase):
    """Everybody of ScopeTestCase is called '<name> X' and has one attendance, leave and expense."""
    LISTS = {'attendance_results': 'attendance.view', 'expense_results': 'expense.view', 'leave_results': 'leave.view'}

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for person in (cls.staff, cls.stranger):
            asset = Asset.objects.create(asset_type='laptop', asset_tag=f'X-{person.employee_id}', name='Laptop')
            AssetAssignment.objects.create(asset=asset, employee=person.master_employee)
        run = PayrollRun.objects.create(period_start=cls.today.replace(day=1), period_end=cls.today)
        for person in (cls.staff, cls.stranger):
            EmployeePayrollCalculation.objects.create(payroll_run=run, employee=person.master_employee, gross_salary=1, payment_mode='bank', total_earnings=1,
                                                      total_deductions=0, net_payable=1, bank_payable=1, cash_payable=0, structure_snapshot={})
        Asset.objects.create(asset_type='laptop', asset_tag='X-free', name='Laptop')
        kind = ProjectType.objects.create(name='Search type')
        for branch in (cls.dhaka, cls.ctg):
            project = Project.objects.create(name=f'Tower {branch.name}', branch=branch, start_date=cls.today, project_type=kind)
            ProjectTask.objects.create(project=project, order=1, activity=f'Concrete {branch.name}')

    def search(self, person, query=' X'):
        self.login(person)
        response = self.client.get(reverse('admin_panel:global_search'), {'q': query}, headers={'HX-Request': 'true'})
        self.assertEqual(response.status_code, 200)
        return response

    def found(self, response, name):
        return {row.employee for row in response.context[name]}

    def masters(self, response):
        return {row.legacy_profile for row in response.context['results']}

    def palette(self, person, query):
        self.login(person)
        response = self.client.get(reverse('accounts:global_search'), {'query': query})
        self.assertIsNone(response.context['error_message'])
        return response.context['results']

    def palette_labels(self, person, query, kind):
        return [item['label'] for item in self.palette(person, query) if item['label'].startswith(f'{kind}:')]


class AdminSearchTests(SearchTestCase):
    def test_dashboard_permission_alone_finds_nothing(self):
        self.grant(self.staff, 'dashboard.view', 'company')
        for codename in ('employees.view', *self.LISTS.values()):
            self.revoke(self.staff, codename)
        response = self.search(self.staff)
        for name in ('results', 'asset_results', *self.LISTS):
            with self.subTest(name):
                self.assertEqual(list(response.context[name]), [])
        data = self.client.get(reverse('admin_panel:global_search'), {'q': ' X'}).json()
        for name in ('results', 'asset_results', 'attendance_results', 'expense_results'):
            self.assertEqual(data[name], [], name)

    def test_staff_find_only_their_own_records(self):
        self.grant(self.staff, 'dashboard.view', 'own')
        for codename in ('employees.view', *self.LISTS.values()):
            self.grant(self.staff, codename, 'own')
        response = self.search(self.staff)
        self.assertEqual(self.masters(response), {self.staff})
        for name in self.LISTS:
            with self.subTest(name):
                self.assertEqual(self.found(response, name), {self.staff})

    def test_each_type_needs_its_own_permission(self):
        for name, codename in self.LISTS.items():
            with self.subTest(name):
                UserPermissionOverride.objects.filter(user=self.manager.user).delete()
                self.revoke(self.manager, codename)
                response = self.search(self.manager)
                self.assertEqual(list(response.context[name]), [])
                for other in set(self.LISTS) - {name}:
                    self.assertTrue(response.context[other], other)

    def test_manager_finds_the_branch(self):
        response = self.search(self.manager)
        branch = set(self.everyone) - {self.stranger}
        self.assertEqual(self.masters(response), branch)
        for name in self.LISTS:
            with self.subTest(name):
                self.assertEqual(self.found(response, name), branch)
        self.assertEqual({asset.asset_tag for asset in response.context['asset_results']}, {'X-staff', 'X-free'})
        self.assertNotContains(response, 'stranger')

    def test_every_link_of_a_result_opens(self):
        response = self.search(self.manager)
        urls = [reverse('employees:master_detail', args=[row.pk]) for row in response.context['results']]
        urls += [reverse('admin_panel:attendance_detail', args=[row.pk]) for row in response.context['attendance_results']]
        urls += [reverse('expense:expense_detail', args=[row.pk]) for row in response.context['expense_results']]
        for url in urls:
            with self.subTest(url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_hr_finds_every_branch(self):
        self.grant(self.hr, 'expense.view', 'company')
        response = self.search(self.hr)
        self.assertEqual(self.masters(response), set(self.everyone))
        for name in self.LISTS:
            with self.subTest(name):
                self.assertEqual(self.found(response, name), set(self.everyone))
        self.assertEqual(len(response.context['asset_results']), 3)


class PaletteSearchTests(SearchTestCase):
    def test_staff_find_only_themselves(self):
        self.revoke(self.staff, 'employees.view')
        self.assertEqual(self.palette_labels(self.staff, 'stranger', 'Employee'), [])
        for kind in ('Leave', 'Expense'):
            with self.subTest(kind):
                self.assertEqual(self.palette_labels(self.staff, 'peer', kind), [])
                self.assertEqual(len(self.palette_labels(self.staff, 'staff', kind)), 1)
        for text, kind in (('Tower', 'Project'), ('Concrete', 'Task')):
            self.assertEqual(self.palette_labels(self.staff, text, kind), [])

    def test_the_own_leave_and_expense_are_found_without_the_permission(self):
        for codename in ('leave.view', 'expense.view'):
            self.revoke(self.staff, codename)
        for kind in ('Leave', 'Expense'):
            self.assertEqual(len(self.palette_labels(self.staff, 'staff', kind)), 1, kind)
            self.assertEqual(self.palette_labels(self.staff, 'peer', kind), [], kind)

    def test_links_of_staff_open(self):
        for item in self.palette(self.staff, 'staff'):
            if item['label'].startswith(('Leave:', 'Expense:')):
                with self.subTest(item['href']):
                    self.assertEqual(self.client.get(item['href']).status_code, 200)

    def test_the_scope_of_the_role_counts_not_the_field_of_the_employee(self):
        type(self.manager.master_employee).objects.filter(user=self.manager.user).update(data_scope='global')
        for kind in ('Employee', 'Leave', 'Expense'):
            with self.subTest(kind):
                self.assertEqual(self.palette_labels(self.manager, 'stranger', kind), [])
                self.assertEqual(len(self.palette_labels(self.manager, 'peer', kind)), 1)
        for text, kind in (('Tower', 'Project'), ('Concrete', 'Task')):
            self.assertEqual(len(self.palette_labels(self.manager, text, kind)), 1, kind)

    def test_hr_finds_every_branch(self):
        for kind in ('Employee', 'Leave'):
            self.assertEqual(len(self.palette_labels(self.hr, 'stranger', kind)), 1, kind)
        self.assertEqual(self.palette_labels(self.hr, 'stranger', 'Expense'), [])  # HR holds expense.view for itself

    def test_payslips_follow_the_payroll_permission(self):
        self.grant(self.manager, 'payroll.view', 'branch')
        self.assertEqual(len(self.palette_labels(self.manager, 'staff', 'Payslip')), 1)
        self.assertEqual(self.palette_labels(self.manager, 'stranger', 'Payslip'), [])
        self.revoke(self.hr, 'payroll.view')
        self.assertEqual(self.palette_labels(self.hr, 'stranger', 'Payslip'), [])  # not because the role is called hr
        self.grant(self.hr, 'payroll.view', 'company')
        self.assertEqual(len(self.palette_labels(self.hr, 'stranger', 'Payslip')), 1)


class ApprovalTestCase(RightsMixin, ScopeTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.requests = {}
        for person in cls.everyone:
            day = cls.today - timedelta(days=5)
            start = timezone.now() - timedelta(days=5)
            session, closed = [Attendance.objects.create(
                employee=person, date=day - gap, check_in_time=start - gap, check_out_time=end, type='office',
                attendance_type='check_in', status='on_time')
                for gap, end in ((timedelta(0), None), (timedelta(2), start - timedelta(days=2, hours=-8)))]
            cls.requests[person] = {
                'correction': AttendanceCorrectionRequest.objects.create(attendance=closed, reason='x', note='corrected'),
                'forgot_checkout': ForgotCheckoutRequest.objects.create(
                    attendance=session, reason='x', check_out_time=start + timedelta(hours=8), status='pending_hr'),
                'overtime': OvertimeRequest.objects.create(employee=person, date=day, attendance=session, ot_minutes=60),
            }

    URLS = {'correction': 'attendance:process_attendance_correction', 'forgot_checkout': 'attendance:process_forgot_checkout',
            'overtime': 'attendance:process_overtime'}

    def url(self, person, kind):
        return reverse(self.URLS[kind], args=[self.requests[person][kind].pk])

    def process(self, person, kind, action='approve'):
        return self.client.post(self.url(person, kind), {'action': action})

    def assert_refused(self, person):
        for kind, row in self.requests[person].items():
            for action in ('approve', 'reject'):
                with self.subTest(kind=kind, action=action, person=person.full_name):
                    self.assertEqual(self.process(person, kind, action).status_code, 403)
            before = row.status
            row.refresh_from_db()
            self.assertEqual(row.status, before)

    def assert_approved(self, person):
        for kind, row in self.requests[person].items():
            with self.subTest(kind=kind, person=person.full_name):
                self.assertEqual(self.process(person, kind).status_code, 200)
                row.refresh_from_db()
                self.assertEqual(row.status, 'approved')

    def buttons(self, person):
        """The kinds of requests of ``person`` that show an address to process them."""
        page = self.client.get(reverse('attendance:admin_requests'))
        self.assertEqual(page.status_code, 200)
        return {kind for kind in self.URLS if self.url(person, kind) in page.content.decode()}


class StaffApprovalTests(ApprovalTestCase):
    def test_staff_approve_nothing(self):
        self.login(self.staff)
        for person in (self.staff, self.peer, self.stranger):
            self.assert_refused(person)

    def test_scope_own_approves_nothing(self):
        self.grant(self.staff, 'attendance.approve', 'own')
        self.login(self.staff)
        for person in (self.staff, self.peer, self.stranger):
            self.assert_refused(person)
            self.assertEqual(self.buttons(person), set())

    def test_the_role_name_grants_nothing_after_the_permission_is_revoked(self):
        self.revoke(self.hr, 'attendance.approve')
        self.login(self.hr)
        self.assert_refused(self.peer)
        self.assertEqual(self.buttons(self.peer), set())

    def test_self_service_still_works(self):
        self.login(self.staff)
        session = self.attendance[self.staff]
        Attendance.objects.filter(pk=session.pk).update(check_in_time=timezone.now() - timedelta(hours=2))
        sent = {'attendance_id': session.pk, 'reason': 'x', 'check_out_time': (timezone.now() - timedelta(hours=1)).isoformat()}
        for name in ('submit_forgot_checkout', 'submit_attendance_correction'):
            with self.subTest(name):
                self.assertEqual(self.client.post(reverse(f'attendance:{name}'), sent).status_code, 200)
        self.assertTrue(ForgotCheckoutRequest.objects.filter(attendance=session, status='pending_manager').exists())
        self.assertTrue(AttendanceCorrectionRequest.objects.filter(attendance=session, status='pending').exists())


class ManagerApprovalTests(ApprovalTestCase):
    def setUp(self):
        super().setUp()
        self.login(self.manager)

    def test_other_branches_and_own_requests_are_refused(self):
        for person in (self.stranger, self.manager):
            self.assert_refused(person)

    def test_the_own_branch_is_approved(self):
        self.assert_approved(self.staff)

    def test_buttons_show_only_where_they_work(self):
        self.assertEqual(self.buttons(self.staff), set(self.URLS))
        for person in (self.manager, self.stranger):
            self.assertEqual(self.buttons(person), set())

    def test_viewing_the_company_does_not_widen_the_approval(self):
        self.grant(self.manager, 'attendance.view', 'company')
        self.assertContains(self.client.get(reverse('attendance:admin_requests')), 'stranger X')
        self.assertEqual(self.buttons(self.stranger), set())
        self.assertEqual(self.buttons(self.staff), set(self.URLS))


class ReportingManagerTests(ApprovalTestCase):
    """The reporting line gives the first approval of a forgotten check-out; the second belongs to HR."""

    def setUp(self):
        super().setUp()
        self.staff.master_employee.reporting_manager = self.peer.master_employee
        self.staff.master_employee.save()
        self.grant(self.peer, 'attendance.view', 'team')
        self.login(self.peer)

    def test_the_first_step_only(self):
        row = self.requests[self.staff]['forgot_checkout']
        self.assertEqual(self.process(self.staff, 'forgot_checkout').status_code, 403)
        ForgotCheckoutRequest.objects.filter(pk=row.pk).update(status='pending_manager')
        self.assertEqual(self.process(self.staff, 'forgot_checkout').status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.status, 'pending_hr')

    def test_the_second_step_shows_no_approve_button(self):
        def rows():
            page = self.client.get(reverse('attendance:admin_requests')).content.decode()
            start = page.index(f'id="forgot-checkout-row-{self.requests[self.staff]["forgot_checkout"].pk}"')
            return page[start:page.index('</tr>', start)]
        self.assertNotIn('"action": "approve"', rows())
        self.assertIn('"action": "reject"', rows())
        ForgotCheckoutRequest.objects.filter(pk=self.requests[self.staff]['forgot_checkout'].pk).update(status='pending_manager')
        self.assertIn('"action": "approve"', rows())

    def test_nobody_else(self):
        self.assert_refused(self.manager)
        self.assert_refused(self.peer)


class HRApprovalTests(ApprovalTestCase):
    def setUp(self):
        super().setUp()
        self.login(self.hr)

    def test_every_branch_is_approved(self):
        for person in (self.staff, self.stranger, self.manager):
            self.assertEqual(self.buttons(person), set(self.URLS))
            self.assert_approved(person)

    def test_own_requests_are_left_to_somebody_else(self):
        self.assertEqual(self.buttons(self.hr), set())
        self.assert_refused(self.hr)

    def test_the_processed_row_comes_back(self):
        response = self.client.post(self.url(self.stranger, 'correction'), {'action': 'approve'}, headers={'HX-Request': 'true'})
        self.assertContains(response, 'Processed')
