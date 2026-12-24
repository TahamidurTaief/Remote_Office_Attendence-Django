"""Fill a throwaway database for load tests: 200 employees, a year of attendance, 5,000 customers, 20,000 leads and the rest around them.

    DATABASE_URL=postgres://postgres@127.0.0.1:5546/ft_load python scripts/seed_load.py

Refuses every database whose name does not contain "load". Invented data only.
"""
import os
import random
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fieldtrack.settings')
import django  # noqa: E402

django.setup()

from django.contrib.auth import get_user_model  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.utils import timezone  # noqa: E402

from apps.attendance.models import Attendance, AttendanceLocation  # noqa: E402
from apps.branches.models import Branch  # noqa: E402
from apps.crm.models import Account, Lead, Opportunity  # noqa: E402
from apps.employees.models import Department, Designation, Employee, EmployeeProfile  # noqa: E402
from apps.expense.models import Expense, ExpenseCategory  # noqa: E402
from apps.leave.models import LeaveBalance, LeaveRequest, LeaveType  # noqa: E402
from apps.projects.models import Project, ProjectTask, ProjectType  # noqa: E402
from apps.tenants.context import get_default_tenant  # noqa: E402
from apps.tenants.models import TenantMembership  # noqa: E402

PEOPLE, LEADS, DAYS = 200, 20000, 365


def main():
    if 'load' not in str(connection.settings_dict['NAME']):
        sys.exit('This database is not called "...load...". Nothing was changed.')
    pick, today = random.Random(7), timezone.localdate()
    User, tenant = get_user_model(), get_default_tenant()
    branches = list(Branch.objects.all()) or [Branch.objects.create(name='Dhaka', latitude=23.8, longitude=90.4, radius_meters=200)]
    while len(branches) < 5:
        branches.append(Branch.objects.create(name=f'Branch {len(branches)}', latitude=23.8, longitude=90.4, radius_meters=200))
    departments = [Department.objects.get_or_create(name=f'Department {n}', defaults={'is_global': True})[0] for n in range(8)]
    designations = [Designation.objects.get_or_create(name=f'Designation {n}')[0] for n in range(10)]
    start = Employee.objects.count()
    for number in range(start, PEOPLE):
        user = User.objects.create(email=f'load{number}@example.test', phone=f'+88019{number:08d}', role='staff', password='!')
        master = Employee.objects.create(employee_number=f'LD{number:04d}', first_name=pick.choice(('Karim', 'Nusrat', 'Tanvir', 'Rina', 'Omar')), last_name=f'Load {number}',
                                         phone=f'+88016{number:08d}', branch=pick.choice(branches), department=pick.choice(departments),
                                         designation=pick.choice(designations), status='active', user=user, joined_date=today - timedelta(days=800))
        EmployeeProfile.objects.update_or_create(user=user, defaults={
            'employee_id': f'LD{number:04d}', 'full_name': master.get_full_name(), 'branch': master.branch, 'master_employee': master,
            'joined_date': master.joined_date, 'is_active': True, 'department': master.department.name, 'designation': master.designation.name})
        TenantMembership.objects.get_or_create(tenant=tenant, user=user)
    profiles = list(EmployeeProfile.objects.filter(is_active=True))
    print('people', len(profiles), flush=True)

    def at(day, hour, minute):
        return timezone.make_aware(datetime.combine(day, time(hour, minute)))
    if Attendance.objects.count() < 10000:
        for back in range(DAYS, 0, -1):
            day = today - timedelta(days=back)
            if day.weekday() == 4:
                continue
            rows = []
            for profile in profiles:
                if pick.random() < .07:
                    continue
                late = pick.random() < .15
                rows.append(Attendance(employee=profile, date=day, shift_date=day, check_in_time=at(day, 9, pick.randint(20, 59) if late else pick.randint(0, 14)),
                                       check_out_time=at(day, 18, pick.randint(0, 59)), status='late' if late else 'on_time', total_hours=9))
            rows = Attendance.objects.bulk_create(rows, batch_size=1000)
            AttendanceLocation.objects.bulk_create([AttendanceLocation(attendance=row, event='check_in', latitude=23.8, longitude=90.4, address='Office, Dhaka',
                                                                       timestamp=row.check_in_time) for row in rows], batch_size=1000)
    print('attendance', Attendance.objects.count(), flush=True)
    kinds = list(LeaveType.objects.all()) or [LeaveType.objects.create(name=name, default_days_per_year=10, is_active=True) for name in ('Casual', 'Sick', 'Annual')]
    LeaveBalance.objects.bulk_create([LeaveBalance(employee=profile, leave_type=kind, year=today.year, total_days=10) for profile in profiles for kind in kinds], ignore_conflicts=True)
    LeaveRequest.objects.bulk_create([LeaveRequest(employee=pick.choice(profiles), leave_type=pick.choice(kinds), start_date=today - timedelta(days=n % 300),
                                                   end_date=today - timedelta(days=n % 300), reason='Family', number_of_days=1, status=pick.choice(('pending', 'approved', 'rejected')))
                                      for n in range(600)])
    category = ExpenseCategory.objects.first() or ExpenseCategory.objects.create(name='Travel', code='TRV', is_active=True)
    Expense.objects.bulk_create([Expense(employee=pick.choice(profiles), amount=pick.randint(50, 9000), category=category, description='Bus to the site and back',
                                         status=pick.choice(('pending_manager', 'approved', 'rejected'))) for _ in range(1500)])
    kind = ProjectType.objects.first() or ProjectType.objects.create(name='General')
    for number in range(60):
        project = Project.objects.create(name=f'Load project {number}', client_name='Client', location='Dhaka', project_type=kind, start_date=today - timedelta(days=60),
                                         completion_date=today + timedelta(days=60), branch=pick.choice(branches))
        ProjectTask.objects.bulk_create([ProjectTask(project=project, order=n, activity=f'Step {n}: fit the ducts', responsible_person=pick.choice(profiles),
                                                     planned_start=today - timedelta(days=30 - n), planned_finish=today + timedelta(days=n),
                                                     status=pick.choice(('Not Started', 'In Progress', 'Delayed', 'Completed'))) for n in range(1, 31)])
    if Lead.objects.count() < LEADS:  # with accounts, deals and follow-ups
        call_command('seed_crm_demo', clear=True)
        call_command('seed_crm_demo', leads=LEADS)
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('ANALYZE')
    print('leads', Lead.objects.count(), 'accounts', Account.objects.count(), 'deals', Opportunity.objects.count())


if __name__ == '__main__':
    main()
