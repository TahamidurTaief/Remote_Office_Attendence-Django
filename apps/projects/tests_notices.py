"""Who is told about work on tasks and projects: the people it concerns, never the person who did it."""
from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile
from apps.notifications.models import Notification
from apps.projects.models import Project, ProjectTask, ProjectType


class NoticeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        branch = Branch.objects.create(name='HQ', latitude=23.8, longitude=90.4)
        cls.boss = users.create_superuser(email='boss@example.com', password='x-Unit-7788')
        cls.manager, cls.worker, cls.other = (EmployeeProfile.objects.create(
            user=users.create_user(email=f'{name}@example.com', password='x-Unit-7788'), employee_id=f'E-{name}', full_name=name.title(),
            phone=f'+88017000000{number}', joined_date=date(2026, 1, 1), branch=branch) for number, name in enumerate(('manager', 'worker', 'other')))
        cls.project = Project.objects.create(name='Tower', created_by=cls.boss, start_date=date(2027, 1, 1),
                                             project_type=ProjectType.objects.create(name='Test'))
        cls.project.project_managers.add(cls.manager)
        cls.project.project_members.add(cls.worker)
        cls.task = ProjectTask.objects.create(project=cls.project, activity='Ducts', responsible_person=cls.worker, planned_start=date(2027, 6, 7),
                                              planned_finish=date(2027, 6, 9), order=1)

    def setUp(self):
        Notification.objects.all().delete()
        self.client.force_login(self.boss)

    def told(self, **where):
        return sorted(Notification.objects.filter(**where).values_list('recipient__email', 'notif_type'))

    def test_an_assignment_reaches_the_new_person_only(self):
        self.project.project_members.add(self.other)
        answer = self.client.post(reverse('projects:project_task_edit', args=[self.task.pk]), {
            'order': self.task.order, 'activity': 'Ducts', 'responsible_person': self.other.pk, 'planned_start': '2027-06-07',
            'planned_finish': '2027-06-09', 'status': self.task.status, 'progress_percent': 0, 'points': self.task.points})
        self.assertEqual(answer.status_code, 302, answer.context and answer.context['form'].errors)
        self.task.refresh_from_db()
        self.assertEqual(self.task.responsible_person, self.other)
        self.assertEqual(self.told(), [('other@example.com', 'task_assigned')])
        self.assertEqual(Notification.objects.get().actor, self.boss)

    def test_a_changed_status_reaches_the_person_of_the_task(self):
        self.client.post(reverse('projects:project_task_update_status', args=[self.task.pk]), {'status': 'In Progress'})
        self.assertIn(('worker@example.com', 'task_updated'), self.told())

    def test_nothing_is_said_when_nothing_changed(self):
        self.task.save()
        self.assertEqual(self.told(), [])

    def test_a_comment_reaches_the_team_without_its_author(self):
        self.client.force_login(self.worker.user)
        answer = self.client.post(reverse('projects:task_add_reply_api', args=[self.task.pk]), {'message': 'Done tomorrow'})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(self.told(), [('manager@example.com', 'project_activity')])
        self.assertIn('Done tomorrow', Notification.objects.get().message)

    def test_many_changes_at_once_are_one_message(self):
        more = [ProjectTask.objects.create(project=self.project, activity=f'Part {number}', responsible_person=self.worker, order=number + 2) for number in range(4)]
        Notification.objects.all().delete()
        self.client.post(reverse('projects:project_task_bulk_status', args=[self.project.pk]),
                         {'task_ids': [task.pk for task in more], 'status': 'In Progress'})
        self.assertEqual(set(ProjectTask.objects.filter(pk__in=[task.pk for task in more]).values_list('status', flat=True)), {'In Progress'})
        self.assertEqual(len(self.told(recipient=self.worker.user)), 1)

    def test_who_does_not_work_on_the_project_hears_nothing(self):
        from apps.projects.services import notices
        notices.project_changed(self.project, 'Changed: status', self.boss)
        self.assertEqual(self.told(), [('manager@example.com', 'project_activity'), ('worker@example.com', 'project_activity')])
