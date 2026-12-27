"""One person who can check in, with a photo, at an office in Dhaka. Run by serve.sh in an empty database."""
import os

import django

django.setup()

from apps.accounts.models import CustomUser  # noqa: E402
from apps.attendance.models import AttendancePolicy  # noqa: E402
from apps.branches.models import Branch  # noqa: E402
from apps.employees.models import EmployeeProfile  # noqa: E402

branch = Branch.objects.create(name='Head office', address='Dhaka', latitude=23.8103, longitude=90.4125)
AttendancePolicy.objects.create(branch=branch, photo_required=True, geofencing_policy='disabled', allow_outside_geofence=True)
user = CustomUser.objects.create_user(email='staff@example.test', password=os.environ['APP_TEST_PASSWORD'])
EmployeeProfile.objects.create(user=user, employee_id='EMP-1', full_name='Emulator Tester', phone='01700000000',
                               joined_date='2026-01-01', branch=branch, is_active=True)
print('ready: staff@example.test')
