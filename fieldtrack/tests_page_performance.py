"""List pages keep a flat query count and a bounded payload as data grows."""
import datetime
import importlib.util
import json
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from apps.admin_panel.dashboard_cache import cached_dashboard_data
from apps.attendance.models import Attendance
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile
from apps.expense.models import Expense, ExpenseCategory
from apps.leave.models import LeaveRequest, LeaveType
from apps.projects.models import Project, ProjectTask, ProjectType


class ListPageScalingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin = User.objects.create_superuser(email='root@example.com', password='x-Unit-7788')
        cls.branch = Branch.objects.create(name='B', address='x', latitude=23.8, longitude=90.4, radius_meters=100)
        cls.kind = ProjectType.objects.create(name='HVAC scaling')
        cls.category = ExpenseCategory.objects.create(name='Travel scaling', code='TRVSC')
        cls.department = Department.objects.create(name='D scaling')
        cls.designation = Designation.objects.create(name='E scaling')
        cls.today = timezone.localdate()
        cls.add_people(0, 5)

    @classmethod
    def add_people(cls, start, stop):
        User = get_user_model()
        for i in range(start, stop):
            user = User.objects.create(email=f'p{i}@example.com', phone=f'+88019{i:08d}', role='staff')
            master = Employee.objects.create(
                employee_number=f'SC{i:03d}', first_name=f'P{i}', last_name='X', phone=f'+88016{i:08d}', branch=cls.branch,
                department=cls.department, designation=cls.designation, status='active', user=user)
            profile, _ = EmployeeProfile.objects.update_or_create(user=user, defaults={
                'employee_id': f'SC{i:03d}', 'full_name': f'P{i} X', 'branch': cls.branch, 'master_employee': master,
                'joined_date': cls.today - datetime.timedelta(100), 'is_active': True})
            project = Project.objects.create(name=f'Pr{i}', client_name='c', location='l', project_type=cls.kind,
                                             start_date=cls.today, branch=cls.branch)
            ProjectTask.objects.create(project=project, order=1, activity="Fit \"A\" & <b>'pipe'</b>", responsible_person=profile,
                                       planned_start=cls.today, planned_finish=cls.today)
            Expense.objects.create(employee=profile, amount=10, category=cls.category, description='x')

    def setUp(self):
        self.client.force_login(self.admin)

    def queries(self, name):
        self.client.get(reverse(name))
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse(name))
        self.assertEqual(response.status_code, 200, name)
        return len(captured)

    def test_query_counts_do_not_grow_with_rows(self):
        names = ['admin_panel:dashboard', 'payroll:payment_destinations', 'leave:admin_balances', 'expense:admin_expense_list',
                 'projects:project_list', 'projects:global_task_list', 'schedule:month_view', 'employees:master_list']
        before = {name: self.queries(name) for name in names}
        self.add_people(5, 32)
        for name in names:
            with self.subTest(name=name):
                self.assertLessEqual(self.queries(name), before[name] + 3)
                self.assertLessEqual(self.queries(name), 70 if name == 'admin_panel:dashboard' else 25)

    def test_lists_are_paginated_and_links_keep_filters(self):
        self.add_people(5, 32)
        for name in ('payroll:payment_destinations', 'leave:admin_balances', 'expense:admin_expense_list', 'projects:project_list'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).context['page_obj'].paginator.num_pages > 1, True)
        html = self.client.get(reverse('expense:admin_expense_list') + '?status=all').content.decode()
        self.assertIn('?status=all&amp;page=', html)

    def test_calendar_sends_each_event_once_and_escaped(self):
        html = self.client.get(reverse('schedule:month_view')).content.decode()
        data = json.loads(re.search(r'<script id="calendar-data" type="application/json">(.*?)</script>', html, re.S).group(1))
        events = data['days'][self.today.isoformat()]
        self.assertEqual((len(events['items']), sum(events['counts'].values())), (3, 5))  # what fits the box; the rest comes when the day is opened
        day = self.client.get(reverse('schedule:month_view'), {'day': self.today.isoformat()}).json()
        self.assertEqual(sum('pipe' in e['title'] for e in day['events']), 5)
        self.assertNotIn("<b>'pipe'", html)
        self.assertEqual(html.count("'pipe'"), html.count('calendar-data') and html.count("\\u003Cb\\u003E'pipe'"))


class PageWeightTests(ListPageScalingTests):
    """Every page of the menus, with enough records to fill its lists: at most 120 KB of HTML and 30 queries; dashboards 12 on a repeat visit."""
    test_query_counts_do_not_grow_with_rows = test_lists_are_paginated_and_links_keep_filters = test_calendar_sends_each_event_once_and_escaped = None

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.add_people(5, 45)
        people = list(EmployeeProfile.objects.filter(employee_id__startswith='SC'))
        kind = LeaveType.objects.create(name='Casual weight', default_days_per_year=10)
        now = timezone.now()
        Attendance.objects.bulk_create(Attendance(
            employee=person, date=cls.today - datetime.timedelta(day), attendance_type='check_in', status='on_time', shift_date=cls.today - datetime.timedelta(day),
            check_in_time=now - datetime.timedelta(day, hours=9), check_out_time=now - datetime.timedelta(day)) for person in people for day in range(1, 11))
        LeaveRequest.objects.bulk_create(LeaveRequest(employee=person, leave_type=kind, start_date=cls.today, end_date=cls.today, reason='Family matter', status='pending', number_of_days=1) for person in people)
        project = Project.objects.create(name='Long project', client_name='c', location='l', project_type=cls.kind, start_date=cls.today, branch=cls.branch)
        ProjectTask.objects.bulk_create(ProjectTask(project=project, order=n, activity=f'Step {n}: fit the ducts', responsible_person=people[n % 45], planned_start=cls.today,
                                                    planned_finish=cls.today + datetime.timedelta(30), status='Delayed' if n % 5 == 0 else 'Not Started') for n in range(1, 61))
        cls.project = project

    def test_pages(self):
        cache.clear()
        spec = importlib.util.spec_from_file_location('measure_pages', settings.BASE_DIR / 'scripts' / 'measure_pages.py')
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        found = {name: (url, tool.measure(self.client, url)) for name, url in tool.pages().items() if url}
        self.assertGreater(len(found), 70)
        for name, (url, page) in found.items():
            with self.subTest(page=name):
                self.assertLess(page['status'], 400, url)
                self.assertLessEqual(page['bytes'], tool.BYTES)
                if name not in tool.DASHBOARDS:
                    self.assertLessEqual(page['queries'], tool.QUERIES)
        with override_settings(DASHBOARD_CACHE_SECONDS=30):
            for name in tool.DASHBOARDS:
                with self.subTest(dashboard=name):
                    self.assertLessEqual(tool.measure(self.client, found[name][0])['queries'], tool.DASHBOARD_QUERIES)

    def test_own_changes_show_at_once_on_a_kept_dashboard(self):
        with override_settings(DASHBOARD_CACHE_SECONDS=30):
            cache.clear()
            user = self.admin
            calls = []
            build = lambda: calls.append(1) or {'n': len(calls)}
            self.assertEqual([cached_dashboard_data(user, 'x', build)['n'] for _ in range(2)], [1, 1])
            self.client.post(reverse('notifications:mark_all_read'))
            self.assertEqual(cached_dashboard_data(user, 'x', build)['n'], 2)

    def test_a_long_project_sends_its_tasks_and_dialogs_when_they_are_needed(self):
        url = reverse('projects:project_detail', args=[self.project.pk])
        page = self.client.get(url)
        html = page.content.decode()
        self.assertEqual(html.count('<tr id="task-row-'), 12)
        self.assertEqual(html.count('Delay alert'), 1)  # it was printed once for each late task
        self.assertContains(page, '12 tasks marked')
        self.assertNotIn('id="modal-add-task-modal"', html)
        dialogs = self.client.get(url, {'part': 'dialogs'}).content.decode()
        for name in ('modal-add-task-modal', 'modal-delete-project-modal', 'modal-reject-task-modal', 'modal-bulk-delete-tasks-modal', 'drawer-task-detail-drawer'):
            self.assertEqual(dialogs.count(f'id="{name}"'), 1, name)
        self.assertNotIn('<html', dialogs)
        self.assertRegex(dialogs, r'name="order"[^>]*value="61"')
        shown, start = re.findall(r'id="task-row-(\d+)"', html), 12
        while start:
            rows = self.client.get(url, {'part': 'tasks', 'start': start})
            shown += re.findall(r'id="task-row-(\d+)"', rows.content.decode())
            start = rows.context['next_start']
        self.assertEqual(shown, [str(pk) for pk in self.project.tasks.order_by('order').values_list('pk', flat=True)])
        self.client.force_login(EmployeeProfile.objects.filter(employee_id='SC001').first().user)
        for part in ('dialogs', 'tasks'):
            self.assertIn(self.client.get(url, {'part': part}).status_code, (302, 403, 404), part)

    def test_the_org_chart_asks_for_all_photos_at_once(self):
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(self.client.get(reverse('employees:org_chart')).status_code, 200)
        self.assertLessEqual(len(captured), 20)

    def test_the_timeline_opens_with_work_and_expenses(self):
        person = Employee.objects.get(employee_number='SC001')
        page = self.client.get(reverse('employees:employee_timeline', args=[person.pk]))
        self.assertContains(page, 'Travel scaling')


class BranchSettingsTests(ListPageScalingTests):
    test_query_counts_do_not_grow_with_rows = test_lists_are_paginated_and_links_keep_filters = test_calendar_sends_each_event_once_and_escaped = None

    def test_saving_a_branch_keeps_its_working_days(self):
        """The form had no field for them, and the server took that for "none"."""
        url = reverse('admin_panel:schedule_settings')
        page = self.client.get(url, {'branch': self.branch.pk})
        schedule = OfficeSchedule.objects.get(branch=self.branch)
        self.assertEqual(page.content.decode().count('name="working_days"'), 7)
        fields = {'branch_id': self.branch.pk, 'office_start_time': '09:30', 'office_end_time': '18:00', 'late_after_minutes': 10}
        self.assertRedirects(self.client.post(url, fields), f'{url}?branch={self.branch.pk}')
        before = list(schedule.working_days)
        schedule.refresh_from_db()
        self.assertEqual((schedule.working_days, str(schedule.office_start_time)), (before, '09:30:00'))
        self.client.post(url, {**fields, 'has_working_days': 1, 'working_days': ['sunday', 'monday', 'nonsense']})
        schedule.refresh_from_db()
        self.assertEqual(schedule.working_days, ['sunday', 'monday'])
