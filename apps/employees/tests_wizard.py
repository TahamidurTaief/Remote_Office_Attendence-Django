import time
from unittest.mock import patch
from django.test import TestCase, Client
from django.urls import reverse
from django.core.exceptions import PermissionDenied
from django.contrib.auth import get_user_model
from apps.employees.models import Employee, EmployeeStatus, EmployeeProfile, Department, Designation
from apps.branches.models import Branch
from apps.accounts.rbac_models import Role, UserRoleAssignment
from apps.employees.wizard_service import WizardDraftManager, DRAFT_SESSION_KEY

User = get_user_model()


class EmployeeWizardFullTestSuite(TestCase):
    """
    Rigorously tests the employee create/edit wizard:
    - Direct step clicks
    - No-reload HTMX navigation
    - Current-step saving
    - Data restoration
    - Partial-step navigation
    - Final full validation
    - Create and edit workflows
    - Back/forward/refresh
    - Duplicate submission
    - Expired draft
    - Unauthorized draft access
    - Atomic rollback
    """

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_superuser(
            email='admin_wiz@example.com',
            password='Password123!'
        )
        self.client.force_login(self.admin_user)

        self.branch = Branch.objects.create(name='Main Branch', address='123 Test St', latitude=23.7, longitude=90.3)
        self.dept = Department.objects.create(name='Engineering', code='ENG')
        self.desig = Designation.objects.create(name='Software Engineer', department=self.dept)
        self.role = Role.objects.create(name='Staff Role', code='staff', is_active=True)

    def test_direct_step_clicks_htmx_no_reload(self):
        """Clicking any step counter directly performs HTMX partial swap without reload."""
        url = reverse('employees:employee_wizard')
        data = {
            'employee_number': 'EMP-HTMX-001',
            'first_name': 'Htmx',
            'last_name': 'Navigator',
            'personal_email': 'htmx@example.com',
            'phone': '+8801711000001',
            'target_step': '3'  # User clicked Step 3 directly
        }
        response = self.client.post(url, data, HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'employees/wizard/wizard_content.html')
        self.assertIn('HX-Push-Url', response.headers)
        self.assertIn('/step/3/', response.headers['HX-Push-Url'])

        emp = Employee.objects.get(employee_number='EMP-HTMX-001')
        self.assertEqual(emp.first_name, 'Htmx')

    def test_current_step_saving_and_data_restoration(self):
        """Current step's submitted data is saved and restored when navigating back."""
        # 1. Start wizard, fill Step 1, navigate to Step 2
        url_s1 = reverse('employees:employee_wizard')
        self.client.post(url_s1, {
            'employee_number': 'EMP-RESTORE-001',
            'first_name': 'Restore',
            'last_name': 'User',
            'personal_email': 'restore@example.com',
            'phone': '+8801711000002',
            'target_step': '2'
        }, HTTP_HX_REQUEST='true')

        emp = Employee.objects.get(employee_number='EMP-RESTORE-001')

        # 2. In Step 2, enter shift info and navigate to Step 3
        url_s2 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 2})
        self.client.post(url_s2, {
            'branch': self.branch.pk,
            'department': self.dept.pk,
            'designation': self.desig.pk,
            'employment_type': 'full_time',
            'joined_date': '2026-01-15',
            'shift': 'Morning Shift (8AM - 4PM)',
            'weekly_holiday_policy': 'Friday, Saturday',
            'target_step': '3'
        }, HTTP_HX_REQUEST='true')

        # 3. Now navigate back to Step 2 via GET
        response = self.client.get(url_s2, HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertEqual(str(form.initial.get('shift')), 'Morning Shift (8AM - 4PM)')
        self.assertEqual(str(form.initial.get('weekly_holiday_policy')), 'Friday, Saturday')

    def test_partial_step_navigation_retains_incomplete_state(self):
        """Allows navigation when step is partially completed, retaining incomplete state."""
        url = reverse('employees:employee_wizard')
        # Enter only first_name (missing required last_name and employee_number)
        response = self.client.post(url, {
            'first_name': 'PartialOnly',
            'target_step': '2'
        }, HTTP_HX_REQUEST='true')

        self.assertEqual(response.status_code, 200)
        # Verify step 1 has incomplete or error status
        statuses = response.context['step_statuses']
        self.assertIn(statuses.get(1), ('incomplete', 'error'))

        # Check that the draft safely preserved the entered partial first_name
        draft = WizardDraftManager.get_draft(self.client.session, self.admin_user.id)
        self.assertIsNotNone(draft)
        self.assertEqual(draft['step_data'].get('1', {}).get('first_name'), 'PartialOnly')

    def test_final_full_validation_blocks_incomplete_records(self):
        """Final submission at Step 8 validates entire wizard and blocks incomplete records."""
        emp = Employee.objects.create(
            employee_number='EMP-INCOMPLETE-001',
            first_name='Incomplete',
            last_name='OnlyLast',
            status=EmployeeStatus.DRAFT
        )

        session = self.client.session
        session[DRAFT_SESSION_KEY] = {
            f"emp_{emp.uuid}": {
                'user_id': self.admin_user.id,
                'updated_at': time.time(),
                'step_data': {'1': {'first_name': 'Incomplete'}},
                'step_statuses': {'1': 'incomplete'},
                'step_errors': {'1': {'personal_email': ['This field is required.']}}
            }
        }
        session.save()

        url_s8 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 8})
        response = self.client.post(url_s8, {'action': 'approve'}, HTTP_HX_REQUEST='true')
        # Must return 200 with error summary, not 302 redirect
        self.assertEqual(response.status_code, 200)
        self.assertIn('validation_errors', response.context)
        self.assertTrue(len(response.context['validation_errors']) > 0)

        emp.refresh_from_db()
        self.assertEqual(emp.status, EmployeeStatus.DRAFT)  # Must NOT be Active

    def test_create_workflow_complete_to_active(self):
        """Complete create workflow from Step 1 to Step 8 resulting in Active employee."""
        # Step 1
        r1 = self.client.post(reverse('employees:employee_wizard'), {
            'employee_number': 'EMP-FLOW-001',
            'first_name': 'Full',
            'last_name': 'Lifecycle',
            'personal_email': 'fullflow@example.com',
            'phone': '+8801711000003',
            'target_step': '2'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(r1.status_code, 200)

        emp = Employee.objects.get(employee_number='EMP-FLOW-001')

        # Step 2
        r2 = self.client.post(reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 2}), {
            'branch': self.branch.pk,
            'department': self.dept.pk,
            'designation': self.desig.pk,
            'employment_type': 'full_time',
            'joined_date': '2026-02-01',
            'shift': 'Day Shift',
            'target_step': '3'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(r2.status_code, 200)

        # Step 3
        r3 = self.client.post(reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 3}), {
            'basic_salary': '55000.00',
            'payment_method': 'bank',
            'bank_name': 'City Bank Ltd',
            'bank_account': '123456789',
            'target_step': '4'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(r3.status_code, 200)

        # Step 4
        r4 = self.client.post(reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 4}), {
            'login_email': 'fullflow_user@example.com',
            'password1': 'StrongPass123!',
            'password2': 'StrongPass123!',
            'roles': [self.role.pk],
            'data_scope': 'branch',
            'target_step': '8'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(r4.status_code, 200)

        # Step 8: Approve
        r8 = self.client.post(reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 8}), {
            'action': 'approve'
        })
        self.assertEqual(r8.status_code, 302)

        emp.refresh_from_db()
        self.assertEqual(emp.status, EmployeeStatus.ACTIVE)
        self.assertIsNotNone(emp.user)
        self.assertEqual(emp.user.email, 'fullflow_user@example.com')
        self.assertTrue(UserRoleAssignment.objects.filter(user=emp.user, role=self.role).exists())

    def test_edit_workflow_preserves_and_updates_data(self):
        """Edit workflow on existing employee updates fields smoothly."""
        emp = Employee.objects.create(
            employee_number='EMP-EDIT-001',
            first_name='InitialName',
            last_name='InitialLast',
            personal_email='edit_initial@example.com',
            phone='+8801711000004',
            status=EmployeeStatus.DRAFT
        )

        url_s1 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 1})
        response = self.client.post(url_s1, {
            'employee_number': 'EMP-EDIT-001',
            'first_name': 'UpdatedName',
            'last_name': 'UpdatedLast',
            'personal_email': 'edit_updated@example.com',
            'phone': '+8801711000004',
            'target_step': '2'
        }, HTTP_HX_REQUEST='true')

        self.assertEqual(response.status_code, 200)
        emp.refresh_from_db()
        self.assertEqual(emp.first_name, 'UpdatedName')
        self.assertEqual(emp.personal_email, 'edit_updated@example.com')

    def test_back_forward_refresh_direct_step_urls(self):
        """Direct step URLs return 200 for full page on browser refresh, partial on HTMX."""
        emp = Employee.objects.create(
            employee_number='EMP-URLS-001',
            first_name='Browser',
            last_name='Nav',
            status=EmployeeStatus.DRAFT
        )

        for s in range(1, 9):
            url = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': s})
            # 1. Full page browser refresh (non-HTMX)
            res_full = self.client.get(url)
            self.assertEqual(res_full.status_code, 200)
            self.assertTemplateUsed(res_full, 'employees/employee_wizard.html')

            # 2. HTMX partial request (back/forward or tab click)
            res_htmx = self.client.get(url, HTTP_HX_REQUEST='true')
            self.assertEqual(res_htmx.status_code, 200)
            self.assertTemplateUsed(res_htmx, 'employees/wizard/wizard_content.html')

    def test_duplicate_employee_submission_prevention(self):
        """Prevent duplicate employee creation when email/phone already belongs to another employee."""
        Employee.objects.create(
            employee_number='EMP-EXISTING-001',
            first_name='Existing',
            last_name='User',
            personal_email='conflict@example.com',
            phone='+8801711999999'
        )

        # Attempt to create new employee with the same email
        url = reverse('employees:employee_wizard')
        response = self.client.post(url, {
            'employee_number': 'EMP-NEW-002',
            'first_name': 'Duplicate',
            'last_name': 'Attempt',
            'personal_email': 'conflict@example.com',
            'phone': '+8801711888888',
            'target_step': '2'
        }, HTTP_HX_REQUEST='true')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Employee.objects.filter(employee_number='EMP-NEW-002').exists())
        self.assertIn(response.context['step_statuses'].get(1), ('incomplete', 'error'))

    def test_expired_draft_fails_safely(self):
        """Expired draft (older than 24 hours) is purged without overwriting database records."""
        # Create session with expired draft
        session = self.client.session
        expired_time = time.time() - 90000  # 25 hours ago
        session[DRAFT_SESSION_KEY] = {
            f"new_{self.admin_user.id}": {
                'user_id': self.admin_user.id,
                'updated_at': expired_time,
                'step_data': {'1': {'first_name': 'OldStaleData'}}
            }
        }
        session.save()

        # Check retrieval returns expired and purges
        draft = WizardDraftManager.get_draft(session, self.admin_user.id)
        self.assertTrue(draft.get('expired'))
        self.assertNotIn(f"new_{self.admin_user.id}", session.get(DRAFT_SESSION_KEY, {}))

    def test_unauthorized_cross_user_draft_access(self):
        """Draft belonging to User A cannot be accessed or modified by User B."""
        session = self.client.session
        session[DRAFT_SESSION_KEY] = {
            'emp_test_key': {
                'user_id': 99999,  # Different user
                'updated_at': time.time(),
                'step_data': {'1': {'first_name': 'SecretData'}}
            }
        }
        session.save()

        # Current user is self.admin_user (id != 99999)
        with self.assertRaises(PermissionDenied):
            WizardDraftManager.get_draft(session, self.admin_user.id, 'test_key')

    def test_atomic_rollback_on_activation_failure(self):
        """If any operation fails during Step 8 approval, entire activation is rolled back."""
        emp = Employee.objects.create(
            employee_number='EMP-ATOMIC-001',
            first_name='Atomic',
            last_name='Test',
            status=EmployeeStatus.DRAFT
        )

        url_s8 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 8})

        # Mock log_audit to simulate database failure during final atomic block
        with patch('apps.employees.wizard_service.log_audit', side_effect=RuntimeError("Simulated audit DB error")):
            with self.assertRaises(RuntimeError):
                self.client.post(url_s8, {'action': 'approve'})

        # Verify rollback: status must STILL be DRAFT
        emp.refresh_from_db()
        self.assertEqual(emp.status, EmployeeStatus.DRAFT)

    def test_step_8_stepper_click_navigates_without_triggering_approval(self):
        """Clicking a step counter from Step 8 navigates to target step without activating employee."""
        emp = Employee.objects.create(
            employee_number='EMP-NAV8-001',
            first_name='NavFrom8',
            last_name='Tester',
            status=EmployeeStatus.DRAFT
        )
        url_s8 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 8})
        response = self.client.post(url_s8, {
            'target_step': '2'
        }, HTTP_HX_REQUEST='true')

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'employees/wizard/wizard_content.html')
        self.assertIn('HX-Push-Url', response.headers)
        self.assertIn('/step/2/', response.headers['HX-Push-Url'])

        emp.refresh_from_db()
        self.assertEqual(emp.status, EmployeeStatus.DRAFT)

    def test_step_5_and_7_stepper_click_navigates_to_target(self):
        """Clicking stepper counters from Step 5 or 7 navigates directly to target step."""
        emp = Employee.objects.create(
            employee_number='EMP-NAV5-001',
            first_name='NavFrom5',
            last_name='Tester',
            status=EmployeeStatus.DRAFT
        )
        url_s5 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 5})
        res5 = self.client.post(url_s5, {
            'target_step': '3',
            'action_type': 'upload'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(res5.status_code, 200)
        self.assertIn('/step/3/', res5.headers.get('HX-Push-Url', ''))

        url_s7 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 7})
        res7 = self.client.post(url_s7, {
            'target_step': '4',
            'action_type': 'assign'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(res7.status_code, 200)
        self.assertIn('/step/4/', res7.headers.get('HX-Push-Url', ''))

    def test_htmx_approval_sets_hx_redirect_header(self):
        """Final approval over HTMX returns redirect with HX-Redirect header."""
        emp = Employee.objects.create(
            employee_number='EMP-HXRED-001',
            first_name='HxRed',
            last_name='User',
            personal_email='hxred@example.com',
            phone='+8801711000088',
            status=EmployeeStatus.DRAFT
        )
        url_s8 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 8})
        response = self.client.post(url_s8, {'action': 'approve'}, HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 302)
        self.assertIn('HX-Redirect', response.headers)
        self.assertIn(f"/employees/{emp.pk}/", response.headers['HX-Redirect'])

    def test_step_6_emergency_contact_persisted_on_finalize(self):
        """Emergency contact details from Step 6 draft are saved into employee model upon approval."""
        emp = Employee.objects.create(
            employee_number='EMP-EMERG-001',
            first_name='Emerg',
            last_name='Contact',
            personal_email='emerg@example.com',
            phone='+8801711000089',
            status=EmployeeStatus.DRAFT
        )
        session = self.client.session
        session[DRAFT_SESSION_KEY] = {
            f"emp_{emp.uuid}": {
                'user_id': self.admin_user.id,
                'updated_at': time.time(),
                'step_data': {
                    '6': {
                        'emergency_contact_name': 'Jane Doe',
                        'emergency_contact_relation': 'Spouse',
                        'emergency_contact_phone': '+8801711000099',
                        'emergency_contact_address': '123 Main St'
                    }
                },
                'step_statuses': {'6': 'complete'},
                'step_errors': {}
            }
        }
        session.save()

        url_s8 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 8})
        res = self.client.post(url_s8, {'action': 'approve'})
        self.assertEqual(res.status_code, 302)

        emp.refresh_from_db()
        self.assertEqual(emp.status, EmployeeStatus.ACTIVE)
        self.assertEqual(emp.emergency_contact_name, 'Jane Doe')
        self.assertEqual(emp.emergency_contact_phone, '+8801711000099')

    def test_duplicate_employee_id_explicit_validation_error(self):
        """Submitting duplicate employee_number raises validation error without silently replacing input."""
        Employee.objects.create(
            employee_number='EMP-DUP-001',
            first_name='First',
            last_name='Holder',
            personal_email='first@example.com',
            phone='+8801711000091'
        )
        url = reverse('employees:employee_wizard')
        response = self.client.post(url, {
            'employee_number': 'EMP-DUP-001',
            'first_name': 'Second',
            'last_name': 'Attempt',
            'personal_email': 'second@example.com',
            'phone': '+8801711000092',
            'target_step': '2'
        }, HTTP_HX_REQUEST='true')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Employee.objects.filter(personal_email='second@example.com').exists())
        self.assertIn(response.context['step_statuses'].get(1), ('incomplete', 'error'))

    def test_wizard_step_4_custom_permissions_override_persistence(self):
        """Step 4 processes custom_permissions JSON and creates/syncs UserPermissionOverride records."""
        import json
        from apps.accounts.rbac_models import UserPermissionOverride, Permission
        from apps.accounts.rbac_registry import RBACRegistryService

        emp = Employee.objects.create(
            employee_number='EMP-OVERRIDE-001',
            first_name='Perm',
            last_name='Tester',
            personal_email='perm_test@example.com',
            phone='+8801711999991',
            status=EmployeeStatus.DRAFT
        )

        perm1 = RBACRegistryService.ensure_permission('attendance.add')
        perm2 = RBACRegistryService.ensure_permission('leave.delete')

        custom_perms_payload = [
            {
                'permission_id': perm1.id,
                'codename': 'attendance.add',
                'name': 'Add Attendance',
                'is_granted': True,
                'data_scope': 'branch'
            },
            {
                'permission_id': perm2.id,
                'codename': 'leave.delete',
                'name': 'Delete Leave',
                'is_granted': False,
                'data_scope': 'own'
            }
        ]

        url_s4 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 4})
        data = {
            'login_email': 'perm_user@example.com',
            'password1': 'StrongPass123!@#',
            'password2': 'StrongPass123!@#',
            'roles': [self.role.pk],
            'data_scope': 'branch',
            'custom_permissions': json.dumps(custom_perms_payload),
            'target_step': '5'
        }
        res = self.client.post(url_s4, data, HTTP_HX_REQUEST='true')
        self.assertEqual(res.status_code, 200)

        emp.refresh_from_db()
        self.assertIsNotNone(emp.user)

        # Check UserPermissionOverride records
        overrides = UserPermissionOverride.objects.filter(user=emp.user)
        self.assertEqual(overrides.count(), 2)

        ov1 = overrides.get(permission__codename='attendance.add')
        self.assertTrue(ov1.is_granted)
        self.assertEqual(ov1.data_scope, 'branch')

        ov2 = overrides.get(permission__codename='leave.delete')
        self.assertFalse(ov2.is_granted)
        self.assertEqual(ov2.data_scope, 'own')

    def test_wizard_step_4_ui_elements_and_dropdown(self):
        """Step 4 template renders role dropdown and custom permissions elements."""
        emp = Employee.objects.create(
            employee_number='EMP-UI-001',
            first_name='UI',
            last_name='Tester',
            personal_email='ui_test@example.com',
            phone='+8801711999992',
            status=EmployeeStatus.DRAFT
        )
        url_s4 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 4})
        res = self.client.get(url_s4, HTTP_HX_REQUEST='true')
        self.assertEqual(res.status_code, 200)
        content = res.content.decode('utf-8')

        # Verify Authorized Dynamic Roles header
        self.assertIn('Authorized Dynamic Roles', content)
        # Verify role tabs and active pills are present
        self.assertIn('All Roles', content)
        self.assertIn('rolesMeta', content)
        # Verify Direct Custom Permissions section is present
        self.assertIn('Direct Custom Permissions (Overrides)', content)
        self.assertIn('custom_permissions', content)

    def test_wizard_step_3_bank_method(self):
        """Step 3 correctly configures bank payment with Bank name, AC Number, and AC Name."""
        emp = Employee.objects.create(
            employee_number='EMP-PAY-001',
            first_name='Bank',
            last_name='User',
            status=EmployeeStatus.DRAFT
        )
        url_s3 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 3})
        res = self.client.post(url_s3, {
            'basic_salary': '60000.00',
            'payment_method': 'bank',
            'bank_name': 'City Bank Ltd',
            'bank_account': '98765432101',
            'account_holder_name': 'Bank User Official',
            'target_step': '4'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(res.status_code, 200)

        emp.refresh_from_db()
        self.assertEqual(emp.payment_method, 'bank')
        self.assertEqual(emp.bank_name, 'The City Bank Limited')
        self.assertEqual(emp.bank_account, '')
        self.assertTrue(hasattr(emp, 'payment_destination'))
        dest = emp.payment_destination
        self.assertEqual(dest.payment_type, 'bank')
        self.assertEqual(dest.get_account_number(), '98765432101')
        self.assertEqual(dest.account_holder_name, 'Bank User Official')

    def test_wizard_step_3_mfs_method(self):
        """Step 3 correctly configures MFS with Banking Method, Transaction Number, and Transaction ID."""
        emp = Employee.objects.create(
            employee_number='EMP-PAY-002',
            first_name='MFS',
            last_name='User',
            status=EmployeeStatus.DRAFT
        )
        url_s3 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 3})
        res = self.client.post(url_s3, {
            'basic_salary': '45000.00',
            'payment_method': 'mfs',
            'mfs_provider': 'bkash',
            'wallet_number': '01711223344',
            'transaction_id': 'TXN-BKASH-7890',
            'target_step': '4'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(res.status_code, 200)

        emp.refresh_from_db()
        self.assertEqual(emp.payment_method, 'mfs')
        self.assertEqual(emp.bank_account, '')
        dest = emp.payment_destination
        self.assertEqual(dest.payment_type, 'mfs')
        self.assertEqual(dest.mfs_provider, 'bkash')
        self.assertEqual(dest.get_wallet_number(), '01711223344')
        self.assertEqual(dest.notes, 'TXN-BKASH-7890')

    def test_wizard_step_3_cash_method(self):
        """Step 3 allows cash payment without extra bank or wallet fields."""
        emp = Employee.objects.create(
            employee_number='EMP-PAY-003',
            first_name='Cash',
            last_name='User',
            status=EmployeeStatus.DRAFT
        )
        url_s3 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 3})
        res = self.client.post(url_s3, {
            'basic_salary': '30000.00',
            'payment_method': 'cash',
            'target_step': '4'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(res.status_code, 200)

        emp.refresh_from_db()
        self.assertEqual(emp.payment_method, 'cash')
        dest = emp.payment_destination
        self.assertEqual(dest.payment_type, 'cash')
        self.assertEqual(dest.bank_name, '')
        self.assertEqual(dest.mfs_provider, '')

    def test_wizard_step_3_multi_method(self):
        """Step 3 allows adding multiple payment methods at a time (e.g. Bank and MFS together)."""
        emp = Employee.objects.create(
            employee_number='EMP-PAY-004',
            first_name='Multi',
            last_name='User',
            status=EmployeeStatus.DRAFT
        )
        url_s3 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 3})
        res = self.client.post(url_s3, {
            'basic_salary': '75000.00',
            'payment_method': 'split',
            'has_secondary': 'true',
            'bank_name': 'Dutch-Bangla Bank Ltd',
            'bank_account': '123456789012',
            'account_holder_name': 'Multi User',
            'mfs_provider': 'nagad',
            'wallet_number': '01811223344',
            'transaction_id': 'TXN-NAGAD-999',
            'target_step': '4'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(res.status_code, 200)

        emp.refresh_from_db()
        self.assertEqual(emp.payment_method, 'split')
        dest = emp.payment_destination
        self.assertEqual(dest.payment_type, 'split')
        self.assertEqual(dest.bank_name, 'Dutch-Bangla Bank Limited')
        self.assertEqual(dest.account_holder_name, 'Multi User')
        self.assertEqual(dest.get_account_number(), '123456789012')
        self.assertEqual(dest.mfs_provider, 'nagad')
        self.assertEqual(dest.get_wallet_number(), '01811223344')
        self.assertEqual(dest.notes, 'TXN-NAGAD-999')

    def test_wizard_step_4_ui_choices(self):
        """Step 3 UI renders Mobile Financial Service and no Mobile Banking."""
        emp = Employee.objects.create(
            employee_number='EMP-PAY-005',
            first_name='UI',
            last_name='Test',
            status=EmployeeStatus.DRAFT
        )
        url_s3 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 3})
        res = self.client.get(url_s3, HTTP_HX_REQUEST='true')
        self.assertEqual(res.status_code, 200)
        content = res.content.decode('utf-8')

        self.assertIn('Mobile Financial Service', content)
        self.assertNotIn('Mobile Banking', content)
        self.assertIn('AC Number', content)
        self.assertIn('AC Name', content)
        self.assertIn('Banking Method', content)
        self.assertIn('Transaction Number', content)
        self.assertIn('Transaction ID', content)

    def test_wizard_step_4_phone_login_creation_and_auth(self):
        """Step 4 allows setting up login via phone number and logging in with it."""
        from django.contrib.auth import authenticate

        emp = Employee.objects.create(
            employee_number='EMP-PHONE-001',
            first_name='Tariq',
            last_name='Islam',
            phone='01872352434',
            status=EmployeeStatus.DRAFT
        )
        url_s4 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 4})
        res = self.client.post(url_s4, {
            'login_method': 'phone',
            'login_phone': '01872352434',
            'password1': 'SecurePass123!',
            'password2': 'SecurePass123!',
            'roles': [self.role.pk],
            'data_scope': 'branch',
            'next_step': '5'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(res.status_code, 200)

        emp.refresh_from_db()
        self.assertIsNotNone(emp.user)
        self.assertEqual(emp.user.phone, '01872352434')
        self.assertIsNone(emp.user.email)

        # Authenticate by phone number directly
        auth_user = authenticate(username='01872352434', password='SecurePass123!')
        self.assertIsNotNone(auth_user)
        self.assertEqual(auth_user.pk, emp.user.pk)

        # Authenticate with +880 variation
        auth_user_var = authenticate(username='+8801872352434', password='SecurePass123!')
        self.assertIsNotNone(auth_user_var)
        self.assertEqual(auth_user_var.pk, emp.user.pk)

        # Activate employee to test Web Login View
        emp.status = EmployeeStatus.ACTIVE
        emp.save()

        anon_client = Client()
        login_res = anon_client.post(reverse('accounts:login'), {
            'email': '01872352434',
            'password': 'SecurePass123!'
        })
        self.assertEqual(login_res.status_code, 302)

    def test_wizard_step_4_email_login_creation_and_auth(self):
        """Step 4 allows setting up login via email and logging in with it."""
        from django.contrib.auth import authenticate

        emp = Employee.objects.create(
            employee_number='EMP-EMAIL-001',
            first_name='Nadia',
            last_name='Akter',
            personal_email='nadia@example.com',
            status=EmployeeStatus.DRAFT
        )
        url_s4 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 4})
        res = self.client.post(url_s4, {
            'login_method': 'email',
            'login_email': 'nadia.login@company.com',
            'password1': 'NadiaPass123!',
            'password2': 'NadiaPass123!',
            'roles': [self.role.pk],
            'data_scope': 'branch',
            'next_step': '5'
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(res.status_code, 200)

        emp.refresh_from_db()
        self.assertIsNotNone(emp.user)
        self.assertEqual(emp.user.email, 'nadia.login@company.com')

        auth_user = authenticate(username='nadia.login@company.com', password='NadiaPass123!')
        self.assertIsNotNone(auth_user)
        self.assertEqual(auth_user.pk, emp.user.pk)

    def test_wizard_step_4_validation_requires_selected_credential(self):
        """Step 4 enforces email when email method selected, and phone when phone method selected."""
        emp = Employee.objects.create(
            employee_number='EMP-VAL-001',
            first_name='Val',
            last_name='Test',
            status=EmployeeStatus.DRAFT
        )
        url_s4 = reverse('employees:employee_wizard_step', kwargs={'uuid': emp.uuid, 'step': 4})

        # Missing email when method is email
        r_email_missing = self.client.post(url_s4, {
            'login_method': 'email',
            'login_email': '',
            'password1': 'Pass123!',
            'password2': 'Pass123!',
            'roles': [self.role.pk]
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(r_email_missing.status_code, 200)
        self.assertIn('Login email is required', r_email_missing.content.decode('utf-8'))

        # Missing phone when method is phone
        r_phone_missing = self.client.post(url_s4, {
            'login_method': 'phone',
            'login_phone': '',
            'password1': 'Pass123!',
            'password2': 'Pass123!',
            'roles': [self.role.pk]
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(r_phone_missing.status_code, 200)
        self.assertIn('Login phone number is required', r_phone_missing.content.decode('utf-8'))



