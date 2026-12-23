"""An Employee created from a profile must not make the next ordinary insert fail on PostgreSQL."""
from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.employees.models import Employee, EmployeeProfile


class EmployeeIdSequenceTests(TestCase):
    def test_new_employee_after_a_profile_was_reconciled(self):
        for number in range(3):
            user = get_user_model().objects.create_user(email=f'seq{number}@example.com', password='x', role='staff')
            EmployeeProfile.objects.create(user=user, employee_id=f'SEQ-{number}', full_name=f'Seq {number}',
                                           phone=f'0170000010{number}', joined_date=date(2025, 1, 1))
        self.assertEqual(Employee.objects.filter(employee_number__startswith='SEQ-').count(), 3)
        for number in range(3):
            Employee.objects.create(employee_number=f'ORD-{number}', first_name='Ordinary', last_name='Employee',
                                    joined_date=date(2025, 1, 1))
        self.assertEqual(Employee.objects.filter(employee_number__startswith='ORD-').count(), 3)
