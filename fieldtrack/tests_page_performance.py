"""List pages keep a flat query count and a bounded payload as data grows."""
import datetime
import json
import re

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeProfile
from apps.expense.models import Expense, ExpenseCategory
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
        self.assertEqual(sum('pipe' in e['title'] for e in events), 5)
        self.assertNotIn("<b>'pipe'", html)
        self.assertEqual(html.count("'pipe'"), html.count('calendar-data') and html.count("\\u003Cb\\u003E'pipe'"))
