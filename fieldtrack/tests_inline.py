"""Leave, expenses, employees and tasks changed in their row: right, scope, trail, refusal, counters. CRM: apps/crm/tests/test_inline.py."""
import json
from datetime import date

from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.crm.tests.base import CRMTestCase
from apps.employees.models import EmployeeProfile, EmploymentHistory
from apps.expense.models import Expense, ExpenseCategory
from apps.leave.models import LeaveRequest, LeaveType
from apps.projects.models import Project, ProjectTask, ProjectType


class RowTests(CRMTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.boss)
        self.worker = EmployeeProfile.objects.get(user=self.seller.user)
        self.other = EmployeeProfile.objects.get(user=self.colleague.user)

    def send(self, url, target, **data):
        return self.client.post(url, data, headers={'hx-request': 'true', 'hx-target': target})

    def events(self, response):
        return json.loads(response['HX-Trigger'])

    def assert_row(self, response, row, kind='success'):
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.decode().lstrip().startswith(f'<tr id="{row}"'), response.content[:200])
        self.assertNotContains(response, '<table')
        self.assertEqual(self.events(response)['ft:toast']['type'], kind)

    def leave(self):
        kind = LeaveType.objects.first() or LeaveType.objects.create(name='Casual', default_days_per_year=10, is_active=True)
        return LeaveRequest.objects.create(employee=self.worker, leave_type=kind, start_date=date(2027, 3, 1), end_date=date(2027, 3, 1), reason='Family', status='pending')

    def test_leave(self):
        for action, status in (('approve', 'approved'), ('reject', 'rejected')):
            item, url = self.leave(), f'leave:{action}_request'
            before = AuditEvent.objects.filter(object_type='LeaveRequest').count()
            page = self.client.get(reverse('leave:admin_dashboard'))
            self.assertContains(page, f'data-ft-row="#leave-row-{item.pk}"')
            waiting = page.context['pending_count']
            response = self.send(reverse(url, args=[item.pk]), f'leave-row-{item.pk}')
            self.assert_row(response, f'leave-row-{item.pk}')
            item.refresh_from_db()
            self.assertEqual((item.status, item.reviewed_by), (status, self.boss))
            self.assertEqual(self.events(response)['ft:counts']['leave-pending'], waiting - 1)
            self.assertGreater(AuditEvent.objects.filter(object_type='LeaveRequest').count(), before)
            self.assertNotContains(response, 'data-ft-row')  # nothing left to press
            self.assert_row(self.send(reverse(url, args=[item.pk]), f'leave-row-{item.pk}'), f'leave-row-{item.pk}', 'error')
        item = self.leave()
        self.client.force_login(self.staff.user)
        self.assertEqual(self.send(reverse('leave:approve_request', args=[item.pk]), f'leave-row-{item.pk}').status_code, 403)
        item.refresh_from_db()
        self.assertEqual(item.status, 'pending')

    def test_without_htmx_the_page_is_opened_again(self):
        self.assertRedirects(self.client.post(reverse('leave:approve_request', args=[self.leave().pk])), reverse('leave:admin_dashboard'))

    def test_expense(self):
        category = ExpenseCategory.objects.first() or ExpenseCategory.objects.create(name='Travel', code='TRV', is_active=True)
        item = Expense.objects.create(employee=self.worker, category=category, amount=500, description='Bus', status='pending_accounts')
        self.assertContains(self.client.get(reverse('expense:admin_expense_list')), f'id="expense-row-{item.pk}"')
        response = self.send(reverse('expense:approve_expense', args=[item.pk]), f'expense-row-{item.pk}')
        self.assert_row(response, f'expense-row-{item.pk}')
        self.assertEqual(self.events(response)['ft:counts'], {'expense-all': 1, 'expense-pending': 0, 'expense-approved': 1, 'expense-rejected': 0})
        self.assertIn('ft:close-modal', self.events(response))
        item = Expense.objects.create(employee=self.worker, category=category, amount=700, description='Taxi', status='pending_manager')
        self.assert_row(self.send(reverse('expense:reject_expense', args=[item.pk]), f'expense-row-{item.pk}', rejection_reason='No receipt'), f'expense-row-{item.pk}')
        item.refresh_from_db()
        self.assertEqual((item.status, item.rejection_reason), ('rejected', 'No receipt'))
        self.assert_row(self.send(reverse('expense:approve_expense', args=[item.pk]), f'expense-row-{item.pk}'), f'expense-row-{item.pk}', 'error')
        self.client.force_login(self.staff.user)
        self.assertEqual(self.send(reverse('expense:approve_expense', args=[item.pk]), f'expense-row-{item.pk}').status_code, 403)

    def test_employee(self):
        url = reverse('employees:toggle_status', args=[self.outsider.pk])
        self.assertContains(self.client.get(reverse('employees:employee_list')), f'hx-post="{url}"')
        for status in ('inactive', 'active'):
            response = self.send(url, f'employee-row-{self.outsider.pk}')
            self.assert_row(response, f'employee-row-{self.outsider.pk}')
            self.outsider.refresh_from_db()
            self.assertEqual(self.outsider.status, status)
            self.assertEqual(EmployeeProfile.objects.get(user=self.outsider.user).is_active, status == 'active')
        self.assertEqual(EmploymentHistory.objects.filter(employee=self.outsider, field_changed='status', approved_by=self.boss).count(), 2)
        self.assertTrue(AuditEvent.objects.filter(object_type='Employee', actor_user=self.boss, action='inactive').exists())
        type(self.outsider).objects.filter(pk=self.outsider.pk).update(status='terminated')
        self.assertEqual(self.send(url, 'x').status_code, 422)
        self.client.force_login(self.staff.user)
        self.assertEqual(self.send(url, 'x').status_code, 403)

    def test_nobody_locks_themselves_out(self):
        self.seller.user.is_superuser = True
        self.seller.user.save()
        self.client.force_login(self.seller.user)
        self.assertEqual(self.send(reverse('employees:toggle_status', args=[self.seller.pk]), 'x').status_code, 422)

    def test_task(self):
        project = Project.objects.create(name='Tower', project_type=ProjectType.objects.create(name='General'), client_name='C', location='Dhaka', branch=self.dhaka,
                                         start_date=timezone.localdate(), completion_date=timezone.localdate())
        project.project_members.add(self.worker)
        task = ProjectTask.objects.create(project=project, order=1, activity='Ducting')
        url, row = reverse('projects:project_task_update_status', args=[task.pk]), f'task-row-{task.pk}'
        self.assertContains(self.client.get(reverse('projects:project_detail', args=[project.pk])), f'id="{row}"')
        self.assertContains(self.client.get(reverse('projects:global_task_list')), f'id="any-task-{task.pk}"')
        response = self.send(url, row, status='In Progress')
        self.assert_row(response, row)
        self.assertEqual(self.events(response)['ft:counts']['task-in_progress'], 1)
        self.assertEqual(self.events(response)['ft:task'], {'id': str(task.pk), 'status': 'In Progress', 'memberId': ''})
        self.assert_row(self.send(url, row, person=self.worker.pk), row)
        self.assert_row(self.send(url, f'any-task-{task.pk}', status='Completed'), f'any-task-{task.pk}')
        for wrong in ({'status': 'Nearly'}, {'person': self.other.pk}, {'person': 'x'}):  # not on this project
            self.assertEqual(self.send(url, row, **wrong).status_code, 422, wrong)
        task.refresh_from_db()
        self.assertEqual((task.status, task.responsible_person), ('Completed', self.worker))
        self.assert_row(self.send(url, row, person=''), row)
        self.assertTrue(AuditEvent.objects.filter(object_type='ProjectTask', object_id=str(task.pk), actor_user=self.boss).exists())
        self.client.force_login(self.staff.user)
        self.assertIn(self.send(url, row, status='Delayed').status_code, (403, 404))
