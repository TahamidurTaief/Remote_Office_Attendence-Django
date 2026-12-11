import json
from datetime import date, timedelta
from html import unescape

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import UserSession
from apps.employees.models import EmployeeProfile
from apps.projects.models import GanttImportBatch, Project, ProjectTask, ProjectTaskReply, ProjectType


class ProjectWorkflowHardeningTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin = User.objects.create_superuser(email='workflow_admin@example.com', password='TestPass123!')
        cls.staff = User.objects.create_user(email='workflow_staff@example.com', password='TestPass123!', role='staff')
        cls.employee = EmployeeProfile.objects.create(
            user=cls.staff, full_name='Workflow Staff', employee_id='WF-001',
            joined_date=date(2025, 1, 1), is_active=True, phone='+8801700000101',
        )
        cls.project = Project.objects.create(
            name='Workflow Project', client_name='Workflow Client', start_date=date(2026, 1, 1),
            created_by=cls.admin, project_type=ProjectType.objects.create(name='Workflow Type'),
        )
        cls.task = ProjectTask.objects.create(
            project=cls.project, activity='Assigned work', responsible_person=cls.employee, order=1,
            status='In Progress', progress_percent=25,
        )

    def setUp(self):
        cache.clear()

    def _login(self, user):
        self.client.force_login(user)
        UserSession.objects.create(
            user=user, session_key=self.client.session.session_key,
            device_id=f'workflow-{user.pk}', is_active=True,
        )

    def test_completion_rejects_invalid_json_and_progress_without_task_changes(self):
        self._login(self.staff)
        url = reverse('projects:staff_task_complete', kwargs={'pk': self.task.pk})
        invalid_payloads = ['{', '[]', 'null', json.dumps({'note': []})]
        invalid_payloads += [json.dumps({'progress_percent': value}) for value in (
            None, True, False, 55.5, 100.0, [], {}, '55.5', -1, 101,
        )]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                response = self.client.post(url, data=payload, content_type='application/json')
                self.assertEqual(response.status_code, 400)
                self.task.refresh_from_db()
                self.assertEqual(self.task.status, 'In Progress')
                self.assertEqual(self.task.progress_percent, 25)
                self.assertIsNone(self.task.pending_progress_percent)
                self.assertIsNone(self.task.completed_at)
        self.assertFalse(self.task.attachments.exists())

    def test_project_log_sync_rejects_non_object_json_without_creating_rows(self):
        from apps.projects.models import DailyProgressLog, ManpowerDeployment
        self._login(self.admin)
        for route, model in (
            ('projects:progress_log_add', DailyProgressLog),
            ('projects:manpower_add', ManpowerDeployment),
        ):
            url = reverse(route, kwargs={'project_id': self.project.pk})
            for payload in ('{', '[]', 'null', '123'):
                with self.subTest(route=route, payload=payload):
                    response = self.client.post(url, data=payload, content_type='application/json')
                    self.assertEqual(response.status_code, 400)
            self.assertFalse(model.objects.filter(project=self.project).exists())

    def test_assigned_employee_valid_json_and_form_submissions_still_require_review(self):
        self._login(self.staff)
        url = reverse('projects:staff_task_complete', kwargs={'pk': self.task.pk})
        for is_json in (True, False):
            with self.subTest(is_json=is_json):
                payload = {'progress_percent': '80', 'note': 'Ready for review'}
                if is_json:
                    response = self.client.post(url, data=json.dumps(payload), content_type='application/json')
                else:
                    response = self.client.post(url, data=payload)
                self.assertEqual(response.status_code, 200)
                self.task.refresh_from_db()
                self.assertEqual(self.task.status, 'Under Review')
                self.assertEqual(self.task.progress_percent, 25)
                self.assertEqual(self.task.pending_progress_percent, 80)
                self.assertEqual(self.task.pending_employee_note, 'Ready for review')
                self.assertIsNone(self.task.completed_at)

    def test_replies_require_object_and_text_and_accept_valid_text(self):
        self._login(self.staff)
        url = reverse('projects:task_add_reply_api', kwargs={'pk': self.task.pk})
        payloads = ['{', '[]', 'null'] + [json.dumps({'message': value}) for value in (
            None, True, 123, [], {}, '   ',
        )]
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post(url, data=payload, content_type='application/json').status_code, 400)
        self.assertFalse(ProjectTaskReply.objects.filter(task=self.task).exists())
        response = self.client.post(url, data=json.dumps({'message': '  Checked installation  '}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ProjectTaskReply.objects.get(task=self.task).message, 'Checked installation')

    def test_filtered_gantt_preview_retains_original_row_index_for_edits(self):
        self._login(self.admin)
        rows = [
            {
                'activity': 'Keep this row', 'planned_start': '2026-01-01', 'planned_finish': '2026-01-02',
                'duration_days': 2, 'progress_percent': 0, 'errors': [], 'warnings': [], 'excluded': False,
            },
            {
                'activity': '', 'planned_start': '2026-01-03', 'planned_finish': '2026-01-04',
                'duration_days': 2, 'progress_percent': 0, 'errors': ['Activity required'],
                'warnings': [], 'excluded': False,
            },
        ]
        batch = GanttImportBatch.objects.create(
            project=self.project, user=self.admin, filename='workflow.xlsx', file_sha256='a' * 64,
            selected_sheet='Schedule', detected_format='generic', staged_data={'rows': rows, 'stats': {}},
            task_count=2, expires_at=timezone.now() + timedelta(hours=1),
        )
        url = reverse('projects:project_gantt_import_preview', kwargs={'pk': self.project.pk, 'batch_id': batch.uuid})
        response = self.client.get(url, {'filter': 'invalid'}, HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['staged_index'] for row in response.context['rows']], [1])
        html = response.content.decode()
        self.assertIn('id="desktop-activity-1"', html)
        self.assertIn('id="mobile-activity-1"', html)
        self.assertIn('"row_idx": "1"', unescape(html))
        self.assertIn('name="value"', html)
        self.assertIn('hx-headers=', html)
        batch.refresh_from_db()
        self.assertNotIn('staged_index', batch.staged_data['rows'][1])
        response = self.client.post(
            url, {'action': 'update_field', 'row_idx': response.context['rows'][0]['staged_index'],
                  'field': 'activity', 'value': 'Corrected intended row'}, HTTP_HX_REQUEST='true',
        )
        self.assertEqual(response.status_code, 200)
        batch.refresh_from_db()
        self.assertEqual(batch.staged_data['rows'][0]['activity'], 'Keep this row')
        self.assertEqual(batch.staged_data['rows'][1]['activity'], 'Corrected intended row')
        self.assertEqual(ProjectTask.objects.filter(project=self.project).count(), 1)

    def test_task_forms_normalize_status_preserve_dates_and_support_commit_false(self):
        from apps.projects.forms import GlobalProjectTaskForm, ProjectTaskForm

        self.project.project_members.add(self.employee)
        dates = {
            'baseline_start': date(2026, 1, 1), 'baseline_finish': date(2026, 1, 2),
            'actual_start': date(2026, 1, 3), 'actual_finish': date(2026, 1, 4),
        }
        ProjectTask.objects.filter(pk=self.task.pk).update(**dates)
        for form_class in (ProjectTaskForm, GlobalProjectTaskForm):
            for status, progress in (('Completed', 100), ('Not Started', 0)):
                with self.subTest(form=form_class.__name__, status=status):
                    ProjectTask.objects.filter(pk=self.task.pk).update(
                        pending_progress_percent=75, pending_employee_note='Awaiting review',
                    )
                    self.task.refresh_from_db()
                    payload = {
                        'order': 1, 'activity': 'Assigned work', 'responsible_person': self.employee.pk,
                        'planned_start': '2026-01-01', 'planned_finish': '2026-01-02', 'duration_days': 2,
                        'points': 10, 'status': status, 'assignment_mode': 'project', 'project': self.project.pk,
                        **{key: value.isoformat() for key, value in dates.items()},
                    }
                    form = form_class(data=payload, instance=self.task)
                    self.assertTrue(form.is_valid(), form.errors)
                    form.save()
                    self.task.refresh_from_db()
                    self.project.refresh_from_db()
                    self.assertEqual(self.task.progress_percent, progress)
                    self.assertIsNone(self.task.pending_progress_percent)
                    self.assertEqual(self.task.pending_employee_note, '')
                    self.assertEqual(self.project.progress_percent, progress)
                    for field, value in dates.items():
                        self.assertEqual(getattr(self.task, field), value)

            self.task.refresh_from_db()
            payload.update(status='Completed', points=0)
            form = form_class(data=payload, instance=self.task)
            self.assertTrue(form.is_valid(), form.errors)
            with self.assertNumQueries(0):
                unsaved = form.save(commit=False)
            self.assertEqual(unsaved.progress_percent, 100)
            self.assertEqual(unsaved.points, 0)
            self.task.refresh_from_db()
            self.assertEqual(self.task.status, 'Not Started')
            self.assertEqual(self.task.progress_percent, 0)
            self.assertEqual(self.task.points, 10)
