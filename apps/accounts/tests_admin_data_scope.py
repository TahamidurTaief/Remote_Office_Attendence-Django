"""The admin pages change records only inside the data scope of the permission, not merely because it exists."""
from datetime import date, timedelta
from importlib import import_module

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.engine import PermissionEngine
from apps.accounts.models import Permission, Role, RolePermission, UserRoleAssignment
from apps.accounts.rbac_registry import RBACRegistryService
from apps.attendance.models import Attendance, AttendancePolicy
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Employee, EmployeeProfile
from apps.expense.models import Expense
from apps.leave.models import LeaveBalance, LeaveRequest, LeaveType


class ScopeTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)
        cls.dhaka, cls.ctg = [Branch.objects.create(name=name, latitude=23.8, longitude=90.4, radius_meters=200) for name in ('Dhaka', 'Chittagong')]
        cls.staff = cls.person('staff', 'staff', cls.dhaka)
        cls.peer = cls.person('peer', 'staff', cls.dhaka)
        cls.stranger = cls.person('stranger', 'staff', cls.ctg)
        cls.manager = cls.person('manager', 'manager', cls.dhaka)
        cls.hr = cls.person('hr', 'hr', cls.dhaka)
        cls.everyone = (cls.staff, cls.peer, cls.stranger, cls.manager, cls.hr)
        cls.casual = LeaveType.objects.create(name='Scope casual', default_days_per_year=10)
        cls.today = timezone.localdate()
        year = cls.today.year
        cls.attendance, cls.leave, cls.balance, cls.expense = {}, {}, {}, {}
        for person in cls.everyone:
            cls.attendance[person] = Attendance.objects.create(
                employee=person, date=cls.today, check_in_time=timezone.now(), type='office', attendance_type='check_in', status='on_time')
            cls.leave[person] = LeaveRequest.objects.create(
                employee=person, leave_type=cls.casual, start_date=date(year, 6, 10), end_date=date(year, 6, 10), reason='x', status='pending')
            cls.balance[person] = LeaveBalance.objects.update_or_create(
                employee=person, leave_type=cls.casual, year=year, defaults={'total_days': 10, 'used_days': 0})[0]
            cls.expense[person] = Expense.objects.create(employee=person, amount=100, description='x', status='pending_manager')

    @classmethod
    def person(cls, name, role, branch):
        user = get_user_model().objects.create_user(email=f'{name}@example.test', password='x-Unit-7788', role=role)
        master = Employee.objects.create(employee_number=name, first_name=name, last_name='X', phone=f'01{abs(hash(name)) % 10**9:09d}',
                                         branch=branch, status='active', user=user)
        profile, _ = EmployeeProfile.objects.update_or_create(user=user, defaults={
            'employee_id': name, 'full_name': f'{name} X', 'branch': branch, 'master_employee': master,
            'joined_date': timezone.localdate() - timedelta(days=400), 'is_active': True})
        user.role_assignments.all().delete()
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code=role))
        return profile

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def login(self, person):
        self.client.force_login(person.user)

    def record_urls(self, person):
        """Every admin address that changes a record of ``person``."""
        return {
            'attendance edit': reverse('admin_panel:attendance_edit', args=[self.attendance[person].pk]),
            'time check': reverse('admin_panel:attendance_approve_time_check', args=[self.attendance[person].pk]),
            'attendance delete': reverse('admin_panel:attendance_delete', args=[self.attendance[person].pk]),
            'leave edit': reverse('admin_panel:leave_request_edit', args=[self.leave[person].pk]),
            'leave delete': reverse('admin_panel:leave_request_delete', args=[self.leave[person].pk]),
            'leave reschedule': reverse('leave:reschedule_request', args=[self.leave[person].pk]),
            'leave approve': reverse('leave:approve_request', args=[self.leave[person].pk]),
            'leave reject': reverse('leave:reject_request', args=[self.leave[person].pk]),
            'leave return': reverse('leave:return_request', args=[self.leave[person].pk]),
            'balance edit': reverse('admin_panel:leave_balance_edit', args=[self.balance[person].pk]),
            'expense edit': reverse('expense:admin_expense_edit', args=[self.expense[person].pk]),
        }

    ADD_PAGES = ('admin_panel:attendance_create', 'admin_panel:manual_entry', 'admin_panel:leave_request_create',
                 'admin_panel:reports_absent_add_leave')

    def leave_data(self, person, **extra):
        year = self.today.year
        return {'employee': person.pk, 'leave_type': self.casual.pk, 'start_date': f'{year}-07-01', 'end_date': f'{year}-07-01',
                'reason': 'x', 'status': 'approved', 'duration_type': 'full', **extra}

    def attendance_data(self, person):
        day = (self.today - timedelta(days=3)).isoformat()
        return {'employee': person.pk, 'date': day, 'check_in_time': f'{day}T09:00', 'check_out_time': f'{day}T17:00',
                'type': 'office', 'status': 'on_time', 'ot_status': 'none', 'admin_override_reason': 'forgot'}

    def assert_refused(self, person):
        for name, url in self.record_urls(person).items():
            with self.subTest(name):
                self.assertEqual(self.client.post(url, {'total_days': 99, 'used_days': 0, 'status': 'approved', 'amount': 1}).status_code, 403)
        self.assertEqual(LeaveRequest.objects.get(pk=self.leave[person].pk).status, 'pending')
        self.assertEqual(LeaveBalance.objects.get(pk=self.balance[person].pk).total_days, 10)
        self.assertEqual(Expense.objects.get(pk=self.expense[person].pk).status, 'pending_manager')
        self.assertTrue(Attendance.objects.filter(pk=self.attendance[person].pk).exists())


class StaffTests(ScopeTestCase):
    def setUp(self):
        super().setUp()
        self.login(self.staff)

    def test_staff_change_nothing_on_the_admin_pages_not_even_their_own(self):
        for person in (self.staff, self.peer):
            with self.subTest(person.full_name):
                self.assert_refused(person)

    def test_staff_open_no_add_page_and_cannot_post_to_one(self):
        for name in self.ADD_PAGES:
            with self.subTest(name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)
                self.assertEqual(self.client.post(reverse(name), self.leave_data(self.staff) | self.attendance_data(self.staff)).status_code, 403)

    def test_staff_cannot_create_change_or_switch_off_a_leave_type(self):
        data = {'name': 'Endless', 'category': 'paid', 'default_days_per_year': 365}
        for url in (reverse('leave:admin_leave_type_add'), reverse('leave:admin_leave_type_edit', args=[self.casual.pk]),
                    reverse('leave:admin_leave_type_delete', args=[self.casual.pk])):
            with self.subTest(url):
                self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertFalse(LeaveType.objects.filter(name='Endless').exists())
        self.assertTrue(LeaveType.objects.get(pk=self.casual.pk).is_active)

    def test_staff_see_only_their_own_attendance(self):
        response = self.client.get(reverse('admin_panel:attendance_list'))
        self.assertEqual([a.employee for a in response.context['attendances']], [self.staff])
        self.assertEqual(response.context['employees'], [self.staff])
        self.assertEqual(response.context['total_present'], 1)
        for name in ('attendance_detail', 'attendance_locations'):
            self.assertEqual(self.client.get(reverse(f'admin_panel:{name}', args=[self.attendance[self.staff].pk])).status_code, 200)
            self.assertEqual(self.client.get(reverse(f'admin_panel:{name}', args=[self.attendance[self.peer].pk])).status_code, 403)

    def test_pages_show_no_button_that_is_refused(self):
        pages = {
            'admin_panel:attendance_list': ('attendance/create/', 'manual-entry/', '/edit/', '/delete/', 'reports/export/'),
            'leave:admin_dashboard': ('requests/create/', '/approve/', '/reject/', '/edit/', '/delete/'),
            'leave:admin_leave_types': ('types/add/', '/edit/', '/delete/', 'add-leave-type-drawer'),
            'expense:admin_expense_list': ('title="Edit Claim"', 'title="Approve Claim"', 'title="Reject Claim"'),
        }
        for name, hidden in pages.items():
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200, name)
            for text in hidden:
                with self.subTest(page=name, button=text):
                    self.assertNotContains(response, text)
        self.assertNotContains(self.client.get(reverse('leave:admin_balance_detail', args=[self.staff.pk])), 'balances/%s/edit' % self.balance[self.staff].pk)

    def test_self_service_still_works(self):
        year = self.today.year
        for name in ('staff:home', 'staff:attendance', 'leave:staff_dashboard', 'leave:staff_request_create', 'expense:staff_expense_list',
                     'expense:staff_expense_create', 'schedule:month_view', 'schedule:shift_schedule'):
            with self.subTest(name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        self.client.post(reverse('leave:staff_request_create'), {
            'leave_type': self.casual.pk, 'start_date': f'{year}-08-03', 'end_date': f'{year}-08-03', 'reason': 'x', 'duration_type': 'full'})
        mine = LeaveRequest.objects.get(employee=self.staff, start_date=f'{year}-08-03')
        self.assertEqual(mine.status, 'pending')
        self.client.post(reverse('leave:cancel_request', args=[mine.pk]))
        mine.refresh_from_db()
        self.assertEqual(mine.status, 'cancelled')
        self.assertEqual(self.client.get(reverse('expense:expense_detail', args=[self.expense[self.staff].pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('expense:expense_detail', args=[self.expense[self.peer].pk])).status_code, 403)

    def test_viewing_the_schedule_does_not_open_the_attendance_policy(self):
        policy = AttendancePolicy.objects.create(branch=None, gps_required='required')
        url = reverse('admin_panel:schedule_settings')
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {'branch_id': 'global', 'gps_required': 'optional'}).status_code, 403)
        policy.refresh_from_db()
        self.assertEqual(policy.gps_required, 'required')

    def test_the_gps_rule_holds_for_scope_own(self):
        from apps.attendance.transaction_service import _is_admin_or_hr
        self.assertTrue(PermissionEngine.evaluate(self.staff.user, 'attendance.edit').allowed)
        self.assertFalse(_is_admin_or_hr(self.staff.user))
        self.assertTrue(_is_admin_or_hr(self.manager.user))
        self.assertTrue(_is_admin_or_hr(self.hr.user))

    def test_staff_cannot_check_in_without_a_location(self):
        AttendancePolicy.objects.create(branch=self.dhaka, gps_required='required', photo_required=False)
        Attendance.objects.filter(employee=self.staff).delete()
        response = self.client.post(reverse('attendance:check_in'), {'type': 'office'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('GPS location is required', response.content.decode())
        self.assertFalse(Attendance.objects.filter(employee=self.staff).exists())


class ManagerTests(ScopeTestCase):
    def setUp(self):
        super().setUp()
        self.login(self.manager)

    def test_other_branches_and_own_records_are_refused(self):
        for person in (self.stranger, self.manager):
            with self.subTest(person.full_name):
                self.assert_refused(person)

    def test_the_own_branch_is_managed(self):
        for name in ('attendance edit', 'leave edit', 'leave reschedule', 'balance edit'):
            with self.subTest(name):
                self.assertEqual(self.client.get(self.record_urls(self.staff)[name]).status_code, 200)
        self.client.post(self.record_urls(self.staff)['balance edit'], {'total_days': 12, 'used_days': 1})
        self.assertEqual(LeaveBalance.objects.get(pk=self.balance[self.staff].pk).total_days, 12)
        self.client.post(self.record_urls(self.staff)['attendance delete'])
        self.assertFalse(Attendance.objects.filter(pk=self.attendance[self.staff].pk).exists())

    def test_choices_and_the_posted_employee_stay_in_the_branch(self):
        branch = {self.staff, self.peer, self.hr}
        for name in self.ADD_PAGES:
            data = self.leave_data(self.staff) | self.attendance_data(self.staff) if 'leave' not in name else self.leave_data(self.staff)
            with self.subTest(name):
                form = self.client.get(reverse(name)).context['form']
                self.assertEqual(set(form.fields['employee'].queryset), branch)
                for outsider in (self.stranger, self.manager):
                    response = self.client.post(reverse(name), data | {'employee': outsider.pk})
                    self.assertIn('employee', response.context['form'].errors)
        # An existing record cannot be handed to somebody outside the branch either.
        self.client.post(self.record_urls(self.staff)['leave edit'], self.leave_data(self.stranger))
        self.assertEqual(LeaveRequest.objects.get(pk=self.leave[self.staff].pk).employee, self.staff)
        self.client.post(reverse('admin_panel:manual_entry'), self.attendance_data(self.staff))
        self.assertEqual(Attendance.objects.filter(employee=self.staff).count(), 2)

    def test_the_list_is_the_branch_whatever_the_filter_says(self):
        url = reverse('admin_panel:attendance_list')
        for query in ('', f'?branch={self.ctg.pk}', f'?employee={self.stranger.pk}', '?status=absent', '?status=on_leave'):
            with self.subTest(query):
                response = self.client.get(url + query)
                self.assertNotIn(self.stranger, [a.employee for a in response.context['attendances']])
        response = self.client.get(url)
        self.assertEqual({a.employee for a in response.context['attendances']}, set(self.everyone) - {self.stranger})
        self.assertEqual(set(response.context['employees']), set(self.everyone) - {self.stranger})
        self.assertEqual(list(response.context['branches']), [self.dhaka])
        self.assertEqual(self.client.get(reverse('admin_panel:attendance_detail', args=[self.attendance[self.stranger].pk])).status_code, 403)

    def test_absent_people_of_other_branches_are_not_listed(self):
        Attendance.objects.all().delete()
        shown = self.client.get(reverse('admin_panel:attendance_list') + '?status=absent').context['attendances']
        self.assertNotIn(self.stranger, [a.employee for a in shown])

    def test_leave_types_belong_to_the_company(self):
        self.assertEqual(self.client.post(reverse('leave:admin_leave_type_add'), {'name': 'Mine', 'default_days_per_year': 1}).status_code, 403)
        self.assertNotContains(self.client.get(reverse('leave:admin_leave_types')), 'types/add/')

    def test_schedule_settings_of_the_own_branch_only(self):
        url = reverse('admin_panel:schedule_settings')
        response = self.client.get(url)
        self.assertEqual([item['branch'] for item in response.context['schedules']], [self.dhaka])
        self.assertNotContains(response, 'Save Global Policy')
        self.assertContains(response, 'Save Dhaka Settings')
        OfficeSchedule.objects.get_or_create(branch=self.ctg)
        for branch in ('global', self.ctg.pk):
            self.assertEqual(self.client.post(url, {'branch_id': branch}).status_code, 403)
        self.assertEqual(self.client.post(url, {'branch_id': self.dhaka.pk, 'late_grace_minutes': 7}).status_code, 302)
        self.assertEqual(AttendancePolicy.objects.get(branch=self.dhaka).late_grace_minutes, 7)

    def test_rows_of_the_manager_have_no_approve_button(self):
        response = self.client.get(reverse('leave:admin_dashboard'))
        self.assertContains(response, reverse('leave:approve_request', args=[self.leave[self.staff].pk]))
        self.assertNotContains(response, reverse('leave:approve_request', args=[self.leave[self.manager].pk]))


class HRTests(ScopeTestCase):
    def setUp(self):
        super().setUp()
        self.login(self.hr)

    def test_hr_works_in_every_branch(self):
        response = self.client.get(reverse('admin_panel:attendance_list'))
        self.assertEqual({a.employee for a in response.context['attendances']}, set(self.everyone))
        self.assertLessEqual({self.dhaka, self.ctg}, set(response.context['branches']))
        filtered = self.client.get(reverse('admin_panel:attendance_list') + f'?branch={self.ctg.pk}')
        self.assertEqual([a.employee for a in filtered.context['attendances']], [self.stranger])
        for name in self.ADD_PAGES:
            form = self.client.get(reverse(name)).context['form']
            self.assertEqual(set(form.fields['employee'].queryset), set(self.everyone))
        for person in (self.stranger, self.hr):  # company scope includes the own records
            self.client.post(self.record_urls(person)['balance edit'], {'total_days': 15, 'used_days': 0})
            self.assertEqual(LeaveBalance.objects.get(pk=self.balance[person].pk).total_days, 15)
        self.client.post(reverse('admin_panel:leave_request_create'), self.leave_data(self.stranger))
        self.assertTrue(LeaveRequest.objects.filter(employee=self.stranger, status='approved').exists())
        self.assertNotEqual(self.client.post(self.record_urls(self.stranger)['leave approve']).status_code, 403)

    def test_hr_creates_and_changes_leave_types(self):
        category = LeaveType._meta.get_field('category').default
        data = {'name': 'Study', 'category': category, 'default_days_per_year': 5}
        self.assertEqual(self.client.post(reverse('leave:admin_leave_type_add'), data).status_code, 302)
        study = LeaveType.objects.get(name='Study')
        self.client.post(reverse('leave:admin_leave_type_edit', args=[study.pk]), data | {'default_days_per_year': 6})
        study.refresh_from_db()
        self.assertEqual(study.default_days_per_year, 6)

    def test_an_expense_is_not_approved_by_its_owner_through_the_edit_form(self):
        finance = self.person('finance', 'finance', self.dhaka)
        claim = Expense.objects.create(employee=finance, amount=5, description='x', status='pending_manager')
        self.login(finance)
        url = reverse('expense:admin_expense_edit', args=[claim.pk])
        self.assertEqual(self.client.post(url, {'status': 'approved'}).status_code, 403)
        self.assertEqual(self.client.post(self.record_urls(self.stranger)['expense edit'], {'amount': 7}).status_code, 302)


class DefaultGrantTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)

    def scope(self, role, codename):
        return RolePermission.objects.filter(role__code=role, permission__codename=codename).values_list('data_scope', flat=True).first()

    def assert_grants(self):
        for role in Role.objects.filter(code__in=RBACRegistryService.SELF_SERVICE_ROLES):
            for codename in RBACRegistryService.SELF_SERVICE_PERMISSIONS:
                with self.subTest(role=role.code, codename=codename):
                    self.assertIsNotNone(self.scope(role.code, codename))
        self.assertEqual(self.scope('staff', 'schedule.view'), 'own')
        self.assertIsNone(self.scope('staff', 'schedule.edit'))
        self.assertIsNone(self.scope('staff', 'schedule.update'))
        self.assertEqual(self.scope('staff', 'expense.view'), 'own')
        self.assertEqual(self.scope('service_engineer', 'leave.add'), 'own')
        self.assertEqual(self.scope('hr', 'expense.view'), 'own')
        self.assertEqual(self.scope('hr', 'leave.view'), 'company')
        self.assertEqual(self.scope('finance', 'expense.view'), 'company')
        self.assertEqual(self.scope('manager', 'schedule.edit'), 'branch')

    def test_new_installations(self):
        self.assert_grants()

    def test_the_migration_corrects_existing_roles(self):
        staff, engineer = (Role.objects.get(code=code) for code in ('staff', 'service_engineer'))
        user = get_user_model().objects.create_user(email='old@example.test', password='x-Unit-7788', role='staff')
        UserRoleAssignment.objects.get_or_create(user=user, role=staff)
        RolePermission.objects.filter(role__in=(staff, engineer), permission__codename__regex=r'^(schedule|expense|leave)').delete()
        for codename in ('schedule.edit', 'schedule.update', 'schedule_calendar_view.edit'):
            RolePermission.objects.create(role=staff, permission=Permission.objects.get(codename=codename), data_scope='branch')
        call_command('bootstrap_rbac', verbosity=0)  # the defaults of these roles were applied before
        self.assertEqual(self.scope('staff', 'schedule.edit'), 'branch')
        before = get_user_model().objects.get(pk=user.pk).rbac_version

        migration = import_module('apps.accounts.migrations.0022_self_service_grants')
        self.assertEqual(migration.SELF_SERVICE_ROLES, RBACRegistryService.SELF_SERVICE_ROLES)
        self.assertEqual(migration.SELF_SERVICE_PERMISSIONS, RBACRegistryService.SELF_SERVICE_PERMISSIONS)
        for _ in range(2):  # a second run changes nothing
            migration.correct_grants(django_apps, None)
            self.assert_grants()
        self.assertIsNone(self.scope('staff', 'schedule_calendar_view.edit'))
        self.assertNotEqual(get_user_model().objects.get(pk=user.pk).rbac_version, before)

    def test_the_migration_keeps_what_an_administrator_chose(self):
        staff = Role.objects.get(code='staff')
        RolePermission.objects.create(role=staff, permission=Permission.objects.get(codename='schedule.edit'), data_scope='own')
        RolePermission.objects.filter(role=staff, permission__codename='expense.view').update(data_scope='team')
        import_module('apps.accounts.migrations.0022_self_service_grants').correct_grants(django_apps, None)
        self.assertEqual(self.scope('staff', 'schedule.edit'), 'own')
        self.assertEqual(self.scope('staff', 'expense.view'), 'team')


class BrokenTemplateTests(ScopeTestCase):
    def test_the_project_page_of_a_manager_with_tasks_opens(self):
        from apps.projects.models import Project, ProjectTask, ProjectType
        project = Project.objects.create(name='Tower', branch=self.dhaka, start_date=self.today,
                                         project_type=ProjectType.objects.create(name='Scope type'))
        project.project_managers.add(self.staff)
        ProjectTask.objects.create(project=project, order=1, activity='Pour concrete')
        self.login(self.staff)
        response = self.client.get(reverse('staff:my_project_detail', args=[project.pk]))
        self.assertContains(response, 'Delete the task “Pour concrete”?')

    def test_the_department_list_has_a_working_delete_address(self):
        department = Department.objects.create(name='Scope department')
        self.client.force_login(get_user_model().objects.create_superuser(email='root@example.test', password='x-Unit-7788'))
        response = self.client.get(reverse('employees:department_list'))
        url = reverse('employees:department_delete', args=[department.pk])
        self.assertContains(response, f"htmx.ajax('POST', '{url}'")
        self.assertNotContains(response, '{% url')
        self.client.post(url)
        self.assertFalse(Department.objects.filter(pk=department.pk).exists())
