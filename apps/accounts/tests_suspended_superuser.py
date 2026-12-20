from datetime import date
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext

from apps.accounts.backends import PhoneOrEmailBackend
from apps.accounts.middleware import SuspendedEmployeeMiddleware
from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeStatus

User = get_user_model()


class SuspendedSuperuserMiddlewareTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="HQ", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Admin", is_global=True)
        cls.desig = Designation.objects.create(name="Director")

        cls.su_no_emp = User.objects.create_superuser(
            email="su_plain@example.com", password="pass"
        )
        cls.su_suspended = User.objects.create_superuser(
            email="su_suspended@example.com", password="pass"
        )
        cls.emp_suspended = Employee.objects.create(
            user=cls.su_suspended,
            employee_number="SU-SUSP-1",
            first_name="Suspended",
            last_name="Admin",
            phone="01720000001",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2024, 1, 1),
            status=EmployeeStatus.SUSPENDED,
            is_suspended=True,
        )

    def _attach_session(self, request):
        SessionMiddleware(lambda r: HttpResponse("ok")).process_request(request)
        request.session.save()
        return request

    def test_1_superuser_linked_to_suspended_employee_is_blocked(self):
        self.client.force_login(self.su_suspended)
        resp = self.client.get("/dashboard/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/?suspended=true", resp.url)

        # API/JSON request gets 403
        self.client.force_login(self.su_suspended)
        api_resp = self.client.get("/api/ping/", HTTP_ACCEPT="application/json")
        self.assertEqual(api_resp.status_code, 403)
        self.assertEqual(api_resp.json()["error"], "Account is suspended.")

    def test_2_superuser_without_employee_allowed_and_zero_extra_queries(self):
        backend = PhoneOrEmailBackend()
        factory = RequestFactory()
        mw = SuspendedEmployeeMiddleware(lambda r: HttpResponse("allowed"))

        request = self._attach_session(factory.get("/dashboard/"))
        with CaptureQueriesContext(connection) as ctx:
            loaded_user = backend.get_user(self.su_no_emp.pk)
            request.user = loaded_user
            resp = mw(request)
            # Second lookup in same request reuses cache
            cached_emp = mw._get_cached_employee(request)

        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(cached_emp)
        # Only 1 user query (with select_related) + session save; 0 extra employee queries
        select_queries = [q["sql"] for q in ctx if "SELECT" in q["sql"]]
        self.assertEqual(len(select_queries), 1, msg=f"Unexpected extra SELECTs: {select_queries}")

    def test_3_user_logs_in_and_out_in_same_request(self):
        backend = PhoneOrEmailBackend()
        factory = RequestFactory()
        mw = SuspendedEmployeeMiddleware(lambda r: HttpResponse("ok"))

        request = self._attach_session(factory.get("/dashboard/"))
        request.user = backend.get_user(self.su_no_emp.pk)
        self.assertIsNone(mw._get_cached_employee(request))

        # Switch to suspended superuser on same request (simulating login in same request)
        request.user = backend.get_user(self.su_suspended.pk)
        resp = mw(request)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/?suspended=true", resp.url)
        self.assertIsInstance(request.user, AnonymousUser)
