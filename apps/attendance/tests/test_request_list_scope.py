from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role, UserRoleAssignment
from apps.attendance.models import Attendance, AttendanceCorrectionRequest
from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeProfile


class BranchManagerRequestListTests(TestCase):
    """The page crashed for branch-scoped users: filter_by_data_scope() was called without a codename."""

    def person(self, name, branch, role):
        user = get_user_model().objects.create_user(email=f'{name}@example.com', password='x-Unit-7788', role=role)
        master = Employee.objects.create(employee_number=name, first_name=name, last_name='X', phone=f'01{len(name):09d}', branch=branch,
                                         department=self.department, designation=self.designation, status='active', user=user)
        profile, _ = EmployeeProfile.objects.update_or_create(user=user, defaults={
            'employee_id': name, 'full_name': name, 'branch': branch, 'master_employee': master,
            'joined_date': timezone.localdate(), 'is_active': True})
        UserRoleAssignment.objects.get_or_create(user=user, role=Role.objects.get(code=role))
        return user, profile

    def test_manager_sees_only_their_branch(self):
        call_command('bootstrap_rbac', verbosity=0)
        self.department = Department.objects.create(name='Scope D')
        self.designation = Designation.objects.create(name='Scope E')
        mine, other = [Branch.objects.create(name=n, address='x', latitude=1, longitude=1, radius_meters=50) for n in ('Mine', 'Other')]
        manager, _ = self.person('manager', mine, 'manager')
        expected = None
        for name, branch in (('insider', mine), ('outsiders', other)):
            _, profile = self.person(name, branch, 'staff')
            attendance = Attendance.objects.create(employee=profile, date=timezone.localdate())
            request = AttendanceCorrectionRequest.objects.create(attendance=attendance, reason='x')
            expected = expected or request.pk
        self.client.force_login(manager)
        response = self.client.get(reverse('attendance:admin_requests'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r.pk for r in response.context['corrections']], [expected])
