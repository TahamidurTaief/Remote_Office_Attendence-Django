import json
from datetime import date, timedelta
from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth import get_user_model
from apps.accounts.models import UserSession
from apps.projects.models import Project, ProjectType, ProjectTask
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile, Designation, Department
from apps.audit.models import AuditEvent

User = get_user_model()


class ProjectCottonUITests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.client = Client()
        self.admin = User.objects.create_superuser(
            email="cotton_admin@example.com",
            password="AdminPass123!",
            role="admin"
        )
        self.staff = User.objects.create_user(
            email="cotton_staff@example.com",
            password="StaffPass123!",
            role="staff"
        )
        self.branch = Branch.objects.create(name="HQ Branch", latitude=23.77, longitude=90.41)
        self.dept = Department.objects.create(name="Engineering")
        self.desig = Designation.objects.create(name="HVAC Engineer")
        self.ptype, _ = ProjectType.objects.get_or_create(name="HVAC Installation")

        self.emp1 = EmployeeProfile.objects.create(
            user=self.admin,
            full_name="Alice Admin",
            employee_id="EMP-001",
            phone="01700000001",
            joined_date=date(2025, 1, 1),
            is_active=True,
            is_project_manager=True
        )
        self.emp2 = EmployeeProfile.objects.create(
            user=self.staff,
            full_name="Bob Staff",
            employee_id="EMP-002",
            phone="01700000002",
            joined_date=date(2025, 1, 1),
            is_active=True
        )

        self.project = Project.objects.create(
            name="Alpha Tower HVAC",
            project_type=self.ptype,
            client_name="Alpha Corp",
            client_email="client@alpha.com",
            location="Downtown Center",
            start_date=date(2026, 1, 1),
            completion_date=date(2026, 6, 30),
            status="In Progress",
            progress_percent=45,
            branch=self.branch,
            created_by=self.admin
        )
        self.project.project_managers.add(self.emp1)
        self.project.site_engineers.add(self.emp2)

        self.task1 = ProjectTask.objects.create(
            project=self.project,
            order=1,
            activity="Duct Layout & Sizing",
            responsible_person=self.emp2,
            planned_start=date(2026, 1, 5),
            planned_finish=date(2026, 1, 20),
            status="Completed",
            progress_percent=100
        )
        self.task2 = ProjectTask.objects.create(
            project=self.project,
            order=2,
            activity="Chiller Piping",
            responsible_person=self.emp2,
            planned_start=date(2026, 1, 22),
            planned_finish=date(2026, 2, 15),
            status="In Progress",
            progress_percent=50
        )

        # Other project for isolation tests
        self.other_project = Project.objects.create(
            name="Beta Plant",
            project_type=self.ptype,
            client_name="Beta Ltd",
            location="Industrial Area",
            start_date=date(2026, 2, 1),
            completion_date=date(2026, 8, 30),
            status="Not Started",
            created_by=self.admin
        )

        # Audit events for project and other project
        AuditEvent.objects.create(
            module="projects",
            action="created",
            object_type="Project",
            object_id=str(self.project.pk),
            object_label=self.project.name,
            actor_user=self.admin,
            actor_role="admin"
        )
        AuditEvent.objects.create(
            module="projects",
            action="updated",
            object_type="Project",
            object_id=str(self.project.pk),
            object_label=self.project.name,
            actor_user=self.admin,
            actor_role="admin"
        )
        AuditEvent.objects.create(
            module="projects",
            action="created",
            object_type="Project",
            object_id=str(self.other_project.pk),
            object_label=self.other_project.name,
            actor_user=self.admin,
            actor_role="admin"
        )

    def _login(self, user):
        self.client.force_login(user)
        UserSession.objects.filter(user=user).update(is_active=False)
        UserSession.objects.create(
            user=user,
            session_key=self.client.session.session_key,
            device_id=f"test-device-{user.pk}",
            is_active=True
        )

    # 1. Route Permissions
    def test_routes_require_authentication(self):
        routes = [
            reverse("projects:project_list"),
            reverse("projects:project_detail", kwargs={"pk": self.project.pk}),
            reverse("projects:project_gantt", kwargs={"pk": self.project.pk}),
            reverse("projects:project_edit", kwargs={"pk": self.project.pk}),
            reverse("projects:project_type_list"),
            reverse("projects:template_list"),
            reverse("projects:template_add"),
            reverse("projects:global_task_list"),
            reverse("projects:global_task_add"),
            reverse("projects:project_task_add", kwargs={"project_id": self.project.pk}),
            reverse("projects:project_task_edit", kwargs={"pk": self.task1.pk}),
            f"{reverse('audit:activity_list')}?module=projects&object_id={self.project.pk}",
        ]
        for url in routes:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302, f"Unauthenticated access to {url} must redirect")

    # 2. Project Detail Route
    def test_project_detail_view_renders_cotton_ui(self):
        self._login(self.admin)
        url = reverse("projects:project_detail", kwargs={"pk": self.project.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        # Verify key project information is present
        self.assertIn("Alpha Tower HVAC", html)
        self.assertIn("Alpha Corp", html)
        self.assertIn("Duct Layout &amp; Sizing", html)
        self.assertIn("Alice Admin", html)
        self.assertIn("Bob Staff", html)

        # Verify cotton component classes rendered
        self.assertIn("ft-card", html)
        self.assertIn("ft-btn", html)
        self.assertIn("ft-badge", html)

    # 3. Project Gantt Route
    def test_project_gantt_view_renders_deterministic_data(self):
        self._login(self.admin)
        url = reverse("projects:project_gantt", kwargs={"pk": self.project.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        self.assertIn("Gantt: Alpha Tower HVAC", html)
        self.assertIn("gantt_tasks_json", resp.context)
        tasks_data = json.loads(resp.context["gantt_tasks_json"])
        self.assertEqual(len(tasks_data), 2)
        self.assertEqual(tasks_data[0]["activity"], "Duct Layout & Sizing")
        self.assertEqual(tasks_data[1]["activity"], "Chiller Piping")

    # 4. Audit Activity Route with Object ID Filtering
    def test_audit_activity_filters_exact_project_object_id(self):
        self._login(self.admin)
        url = f"{reverse('audit:activity_list')}?module=projects&object_id={self.project.pk}"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        events = resp.context["events"]
        # Must only return events for project 1, not project 2
        self.assertGreaterEqual(len(events), 2)
        for ev in events:
            self.assertEqual(ev.object_id, str(self.project.pk))
            self.assertEqual(ev.module.lower(), "projects")
            self.assertNotEqual(ev.object_id, str(self.other_project.pk))

        html = resp.content.decode("utf-8")
        self.assertIn("Back to Project", html)
        self.assertIn(f'value="{self.project.pk}"', html)

    def test_audit_activity_htmx_partial_preserves_object_id(self):
        self._login(self.admin)
        url = f"{reverse('audit:activity_list')}?module=projects&object_id={self.project.pk}&q=alpha"
        resp = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        # In HTMX partial, table or cards rendered with data-object-id
        self.assertIn(f'data-object-id="{self.project.pk}"', html)

    # 5. Project Form Create & Edit Validation
    def test_project_edit_invalid_date_renders_error_summary_and_preserves_values(self):
        self._login(self.admin)
        url = reverse("projects:project_edit", kwargs={"pk": self.project.pk})

        post_data = {
            "name": "Alpha Tower Modified",
            "project_type": self.ptype.pk,
            "client_name": "Alpha Corp",
            "location": "Downtown Center",
            "start_date": "2026-06-01",
            "completion_date": "2026-01-01",  # Invalid: completion before start
            "status": "In Progress",
            "progress_percent": "50",
            "system_type": "VRF System",
            "project_managers": [self.emp1.pk],
            "site_engineers": [self.emp2.pk],
        }

        resp = self.client.post(url, post_data)
        # Form error should return 200 re-rendering the form
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["form"].errors)
        self.assertIn("completion_date", resp.context["form"].errors)

        html = resp.content.decode("utf-8")
        # Ensure error summary and submitted values are rendered
        self.assertIn("Completion date cannot be before the start date", html)
        self.assertIn("Alpha Tower Modified", html)

    def test_project_edit_valid_submission_updates_project(self):
        self._login(self.admin)
        url = reverse("projects:project_edit", kwargs={"pk": self.project.pk})

        post_data = {
            "name": "Alpha Tower Updated Name",
            "project_type": self.ptype.pk,
            "client_name": "Alpha Corp",
            "location": "Downtown Center",
            "start_date": "2026-01-01",
            "completion_date": "2026-07-01",
            "status": "In Progress",
            "progress_percent": "60",
            "system_type": "Chiller",
            "branch": self.branch.pk,
            "project_managers": [self.emp1.pk],
            "site_engineers": [self.emp2.pk],
        }

        resp = self.client.post(url, post_data)
        self.assertEqual(resp.status_code, 302)
        self.project.refresh_from_db()
        self.assertEqual(self.project.name, "Alpha Tower Updated Name")
        # progress_percent is read-only on ProjectForm and remains task-derived
        self.assertEqual(self.project.progress_percent, 75)

    # 6. Query Count Regression Gates
    def test_project_detail_query_count(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._login(self.admin)
        url = reverse("projects:project_detail", kwargs={"pk": self.project.pk})
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(ctx.captured_queries), 35)

    def test_project_gantt_query_count(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._login(self.admin)
        url = reverse("projects:project_gantt", kwargs={"pk": self.project.pk})
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(ctx.captured_queries), 26)  # one of them counts unread announcements for the menu, then it is cached

    # 7. Verification of Zero Raw Controls and Cotton Component Usage in Rendered Templates
    def test_templates_render_cotton_components_and_no_raw_controls(self):
        import re
        self._login(self.admin)

        routes = [
            reverse("projects:project_list"),
            reverse("projects:project_detail", kwargs={"pk": self.project.pk}),
            reverse("projects:project_gantt", kwargs={"pk": self.project.pk}),
            reverse("projects:project_edit", kwargs={"pk": self.project.pk}),
            reverse("projects:project_type_list"),
            reverse("projects:template_list"),
            reverse("projects:template_add"),
            reverse("projects:global_task_list"),
            reverse("projects:global_task_add"),
            reverse("projects:project_task_add", kwargs={"project_id": self.project.pk}),
            reverse("projects:project_task_edit", kwargs={"pk": self.task1.pk}),
            f"{reverse('audit:activity_list')}?module=projects&object_id={self.project.pk}",
        ]

        for url in routes:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Route {url} must return 200")
            html = resp.content.decode("utf-8")

            # Must contain core Cotton component markers
            self.assertIn("ft-card", html, f"{url} missing ft-card")
            self.assertIn("ft-btn", html, f"{url} missing ft-btn")

            # Check that within the main content container, all inputs are hidden or Cotton components
            main_content = html.split("<main", 1)[-1].split("</main>", 1)[0] if "<main" in html else html
            # Ignore search inputs inside c-select dropdown and global shell inputs
            raw_unwrapped = [
                inp for inp in re.findall(r'<input\b[^>]*>', main_content)
                if not any(allowed in inp for allowed in ['type="hidden"', "type='hidden'", 'type="radio"', "searchInput", "ft-cmd-input", "opacity-0", "ft-input", "checkbox"])
            ]
            self.assertEqual(raw_unwrapped, [], f"{url} contains unwrapped raw input: {raw_unwrapped}")

    def test_rendered_html_preserves_alpine_and_htmx_attributes(self):
        self._login(self.admin)
        detail_url = reverse("projects:project_detail", kwargs={"pk": self.project.pk})
        resp = self.client.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        # Tab switching & filter Alpine attributes survive
        self.assertIn("activeTab = 'tasks'", html)
        self.assertIn("statusFilter = 'all'", html)
        self.assertIn("selectedTasks", html)
        self.assertIn("toggleAll()", html)

        # HTMX attributes and CSRF config hook survive
        self.assertIn("hx-post=", html)
        self.assertIn("X-CSRFToken", html)

    def test_project_form_field_level_accessible_red_errors_rendered(self):
        self._login(self.admin)
        url = reverse("projects:project_edit", kwargs={"pk": self.project.pk})

        # Submit invalid data (empty name, invalid date range)
        post_data = {
            "name": "",
            "project_type": self.ptype.pk,
            "client_name": "Alpha Corp",
            "location": "Downtown Center",
            "start_date": "2026-06-01",
            "completion_date": "2026-01-01",
            "status": "In Progress",
            "progress_percent": "50",
            "system_type": "VRF System",
            "project_managers": [self.emp1.pk],
            "site_engineers": [self.emp2.pk],
        }

        resp = self.client.post(url, post_data)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        # Check accessible aria-invalid and red error text / classes
        self.assertIn("aria-invalid=\"true\"", html)
        self.assertIn("ft-error-text", html)
        self.assertIn("border-red-500", html)

    def test_project_material_allows_over_delivery_and_cross_project_dep_blocked(self):
        from apps.projects.forms import ProjectMaterialForm
        from apps.projects.models import TaskDependency
        from django.core.exceptions import ValidationError

        form = ProjectMaterialForm(data={
            "material_name": "Copper Pipe",
            "unit": "meter",
            "required_qty": "10.00",
            "received_qty": "15.00",
            "remarks": "Buffer stock",
        })
        self.assertTrue(form.is_valid(), form.errors)

        other_task = ProjectTask.objects.create(
            project=self.other_project,
            order=1,
            activity="Other Project Task",
        )
        dep = TaskDependency(predecessor=self.task1, successor=other_task, dep_type="FS")
        with self.assertRaises(ValidationError):
            dep.clean()

    def test_csv_export_sanitizes_formulas_and_handles_bad_task_ids(self):
        self._login(self.admin)
        ProjectTask.objects.create(
            project=self.project,
            order=3,
            activity="=CMD('calc')",
            remarks="+SUM(A1:A2)",
        )
        url = reverse("projects:export_tasks_csv", kwargs={"pk": self.project.pk})
        resp = self.client.get(f"{url}?task_ids=invalid,abc")
        self.assertEqual(resp.status_code, 200)
        csv_text = b"".join(resp.streaming_content).decode("utf-8")
        self.assertIn("'=CMD('calc')", csv_text)
        self.assertIn("'+SUM(A1:A2)", csv_text)

    def test_revoked_pm_blocked_across_scoping_and_gantt_import(self):
        from apps.accounts.models import Module, Action, Permission, UserPermissionOverride
        from apps.projects.scoping import get_scoped_project_queryset
        from apps.projects.services.gantt_import import check_gantt_import_permission

        mod, _ = Module.objects.get_or_create(code="projects", defaults={"name": "Projects"})
        act_view, _ = Action.objects.get_or_create(code="view", defaults={"name": "View"})
        act_edit, _ = Action.objects.get_or_create(code="edit", defaults={"name": "Edit"})
        perm_view, _ = Permission.objects.get_or_create(
            codename="projects.view",
            defaults={"module": mod, "action": act_view, "name": "View Projects"},
        )
        perm_edit, _ = Permission.objects.get_or_create(
            codename="projects.edit",
            defaults={"module": mod, "action": act_edit, "name": "Edit Projects"},
        )
        UserPermissionOverride.objects.create(
            user=self.staff, permission=perm_view, is_granted=False
        )
        UserPermissionOverride.objects.create(
            user=self.staff, permission=perm_edit, is_granted=False
        )
        self.project.project_managers.add(self.emp2)

        qs = get_scoped_project_queryset(self.staff, codename="projects.view", action="view")
        self.assertFalse(qs.filter(pk=self.project.pk).exists())

        self.assertFalse(check_gantt_import_permission(self.staff, self.project))

    def test_bulk_status_completed_and_last_task_delete_progress_sync(self):
        self._login(self.admin)
        self.task1.points = 10
        self.task1.save()
        self.task2.points = 10
        self.task2.save()

        bulk_status_url = reverse("projects:project_task_bulk_status", kwargs={"project_id": self.project.pk})
        resp = self.client.post(bulk_status_url, {
            "task_ids": [self.task1.pk, self.task2.pk],
            "new_status": "Completed",
        })
        self.assertEqual(resp.status_code, 302)
        self.task1.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(self.task1.progress_percent, 100)
        self.assertIsNotNone(self.task1.completed_at)
        self.assertEqual(self.project.progress_percent, 100)

        bulk_delete_url = reverse("projects:project_task_bulk_delete", kwargs={"project_id": self.project.pk})
        resp_del = self.client.post(bulk_delete_url, {
            "task_ids": [self.task1.pk, self.task2.pk],
        })
        self.assertEqual(resp_del.status_code, 302)
        self.project.refresh_from_db()
        self.assertEqual(self.project.progress_percent, 0)

        # Zero-point task falls back to simple average of task progress_percent (0%)
        Project.objects.filter(pk=self.project.pk).update(progress_percent=50)
        self.project.refresh_from_db()
        ProjectTask.objects.create(project=self.project, order=1, activity="Zero point milestone", points=0)
        self.project.recalculate_progress()
        self.project.refresh_from_db()
        self.assertEqual(self.project.progress_percent, 0)

    def test_single_status_completion_and_reset_sync_progress_like_bulk(self):
        self._login(self.admin)
        url = reverse("projects:project_task_update_status", kwargs={"pk": self.task2.pk})
        for status, expected_task_progress, expected_project_progress in (
            ("Completed", 100, 100),
            ("Not Started", 0, 50),
        ):
            with self.subTest(status=status):
                ProjectTask.objects.filter(pk=self.task2.pk).update(
                    pending_progress_percent=75,
                    pending_employee_note="Awaiting review",
                )
                response = self.client.post(url, {"status": status})
                self.assertEqual(response.status_code, 200)
                self.task2.refresh_from_db()
                self.project.refresh_from_db()
                self.task1.refresh_from_db()
                self.assertEqual(self.task2.status, status)
                self.assertEqual(self.task2.progress_percent, expected_task_progress)
                self.assertIsNone(self.task2.pending_progress_percent)
                self.assertEqual(self.task2.pending_employee_note, "")
                self.assertEqual(self.project.progress_percent, expected_project_progress)
                self.assertEqual(self.task1.status, "Completed")
                self.assertEqual(self.task1.progress_percent, 100)
                if status == "Completed":
                    self.assertIsNotNone(self.task2.completed_at)
                else:
                    self.assertIsNone(self.task2.completed_at)

    def test_gantt_escapes_script_injection_and_unicode_via_json_script(self):
        import re
        self._login(self.admin)
        malicious = '</script><script>alert(1)</script> "quotes" & প্রকল্প'
        ProjectTask.objects.create(
            project=self.project,
            order=99,
            activity=malicious,
            planned_start=date(2026, 3, 1),
            planned_finish=date(2026, 3, 5),
        )
        gantt_url = reverse("projects:project_gantt", kwargs={"pk": self.project.pk})
        resp = self.client.get(gantt_url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertNotIn("</script><script>alert(1)</script>", html)
        match = re.search(r'<script id="gantt-payload-data" type="application/json">(.*?)</script>', html, re.S)
        self.assertIsNotNone(match)
        payload = json.loads(match.group(1))
        activities = [t.get("activity", "") for t in payload.get("allTasks", [])]
        self.assertIn(malicious, activities)

    def test_sync_uuid_validation_and_timedelta_template_shift(self):
        import uuid
        from apps.projects.models import DailyProgressLog, TaskTemplate, TaskTemplateItem

        self._login(self.admin)
        log_url = reverse("projects:progress_log_add", kwargs={"project_id": self.project.pk})
        bad_resp = self.client.post(
            log_url,
            data=json.dumps({"sync_uuid": "not-a-uuid"}),
            content_type="application/json",
        )
        self.assertEqual(bad_resp.status_code, 400)

        other_uuid = uuid.uuid4()
        other_log = DailyProgressLog.objects.create(
            project=self.other_project,
            date=date(2026, 3, 2),
            planned_work="Other planned",
            completed_work="Other completed",
            supervisor_name="Sup",
            sync_uuid=other_uuid,
        )
        cross_resp = self.client.post(
            log_url,
            data=json.dumps({"sync_uuid": str(other_uuid)}),
            content_type="application/json",
        )
        # Must not return other_project's log id as a success retry
        self.assertNotContains(cross_resp, f'"id": {other_log.id}', status_code=cross_resp.status_code)

        tpl = TaskTemplate.objects.create(name="2-Day Template")
        TaskTemplateItem.objects.create(template=tpl, order=1, activity="T1", default_duration_days=2)
        apply_url = reverse("projects:project_apply_template", kwargs={"project_id": self.project.pk})
        apply_resp = self.client.post(apply_url, {
            "template_id": tpl.pk,
            "start_date": "2026-01-01",
        })
        self.assertEqual(apply_resp.status_code, 302)
        created = ProjectTask.objects.filter(project=self.project, activity="T1").first()
        self.assertIsNotNone(created)
        self.assertEqual(created.planned_start, date(2026, 2, 16))
        self.assertEqual(created.planned_finish, date(2026, 2, 17))

    def test_cotton_bound_fields_preserve_values_and_validation(self):
        from django.template.loader import render_to_string
        from django.test import RequestFactory
        from apps.projects.forms import (
            DailyProgressLogForm, ManpowerDeploymentForm,
            ProjectMaterialForm, ProjectTypeForm,
        )
        request = RequestFactory().get('/')
        request.user = self.admin
        for template, form in (
            ('log_form.html', DailyProgressLogForm(data={
                'date': 'invalid-date', 'manpower_count': '0',
                'planned_work': '<script>bad()</script>',
            })),
            ('manpower_form.html', ManpowerDeploymentForm(data={
                'date': 'invalid-date', 'required_count': '0', 'present_count': '0',
            })),
            ('material_form.html', ProjectMaterialForm(data={
                'required_qty': '0.00', 'received_qty': '0.00',
            })),
            ('project_type_form.html', ProjectTypeForm(data={'name': ''})),
        ):
            with self.subTest(template=template):
                self.assertFalse(form.is_valid())
                html = render_to_string('projects/' + template, {
                    'form': form, 'project': self.project,
                }, request=request)
                self.assertIn('ft-error-text', html)
                self.assertIn('role="alert"', html)
                self.assertIn('ft-input', html)
                self.assertNotIn('<script>bad()</script>', html)
                for field_name in form.data:
                    self.assertIn('name="' + field_name + '"', html)
                for field in form:
                    if field.errors:
                        self.assertIn('id="' + field.auto_id + '_error"', html)
                if 'present_count' in form.data:
                    self.assertIn('value="0"', html)
                if 'received_qty' in form.data:
                    self.assertIn('value="0.00"', html)

    def test_task_status_component_swap_and_edit_controls_keep_identity(self):
        from django.template.loader import render_to_string
        from django.test import RequestFactory
        request = RequestFactory().get('/')
        request.user = self.admin
        self.task2.status = 'Under Review'
        html = render_to_string('projects/partials/task_row.html', {
            'task': self.task2,
        }, request=request)
        self.assertIn(f'id="task-row-{self.task2.pk}"', html)
        self.assertRegex(html, rf'id="task-status-{self.task2.pk}"[^>]*hx-post="[^"]*/{self.task2.pk}/update-status/"')
        self.assertIn('value="Under Review" selected', html)
        self._login(self.admin)
        self.assertRegex(self.client.get(reverse('projects:project_detail', args=[self.project.pk])).content.decode(), 'hx-target="closest tr"')
        self._login(self.admin)
        response = self.client.get(reverse('projects:project_task_edit', kwargs={'pk': self.task1.pk}))
        self.assertContains(response, 'id="project-task-form"')
        self.assertContains(response, 'id="id_status"')
        self.assertContains(response, 'id="id_planned_finish"')
        for field_name in ('points', 'baseline_start', 'baseline_finish', 'actual_start', 'actual_finish', 'employee_note'):
            self.assertContains(response, 'name="' + field_name + '"')

    def test_project_cotton_controls_forward_interactive_attributes(self):
        from html.parser import HTMLParser
        import shutil
        import subprocess

        class Controls(HTMLParser):
            def __init__(self):
                super().__init__()
                self.controls = []
                self.expressions = []

            def handle_starttag(self, tag, attrs):
                for key, value in attrs:
                    if not value:
                        continue
                    if key == 'x-data' or key.startswith(':'):
                        self.expressions.append('return (' + value + ')')
                    elif key.startswith('@') or key in ('x-init', 'x-effect', 'x-show'):
                        self.expressions.append(value)
                if tag in ('button', 'input', 'select', 'textarea'):
                    self.controls.append((tag, dict(attrs)))

        self._login(self.admin)
        detail = self.client.get(reverse('projects:project_detail', kwargs={'pk': self.project.pk}))
        parser = Controls()
        parser.feed(detail.content.decode())
        parser.feed(self.client.get(reverse('projects:project_detail', kwargs={'pk': self.project.pk}), {'part': 'dialogs'}).content.decode())
        self.assertTrue(any(attrs.get('@click') == "activeTab = 'tasks'" for _, attrs in parser.controls))
        self.assertTrue(any(attrs.get('@change') == 'updateSelectAll()' for _, attrs in parser.controls))
        self.assertTrue(any(attrs.get('name') == 'required_qty' and attrs.get('step') == '0.01'
                            for _, attrs in parser.controls))
        expressions = list(parser.expressions)
        listing = self.client.get(reverse('projects:global_task_list'))
        parser = Controls()
        parser.feed(listing.content.decode())
        parser.feed(self.client.get(reverse('projects:global_task_list'), {'part': 'dialogs'}).content.decode())
        expressions.extend(parser.expressions)
        self.assertNotIn("'proj-'", listing.content.decode())
        for name, binding in (
            ('drawer_activity', 'editForm.activity'),
            ('drawer_status', 'editForm.status'),
            ('new_reply_message', 'newReplyMessage'),
        ):
            self.assertTrue(any(attrs.get('name') == name and attrs.get('x-model') == binding
                                for _, attrs in parser.controls), name)
        if shutil.which('node'):
            result = subprocess.run(
                ['node', '-e', 'for (const body of JSON.parse(require("fs").readFileSync(0, "utf8"))) { new Function(body); }'],
                input=json.dumps(expressions), text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_project_pdf_escapes_user_markup_and_does_not_create_signoff(self):
        from apps.projects.models import ProjectSignOff
        self._login(self.admin)
        self.project.name = 'HVAC <broken> & Partners'
        self.project.save(update_fields=['name'])
        ProjectTask.objects.filter(pk=self.task1.pk).update(
            activity='<img src="file:///definitely-not-a-report-image">',
            remarks='Use <angle brackets> & keep text literal',
        )
        ProjectSignOff.objects.filter(project=self.project).delete()
        response = self.client.get(reverse('projects:export_pdf', kwargs={'project_id': self.project.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b'%PDF-'))
        self.assertFalse(ProjectSignOff.objects.filter(project=self.project).exists())

    def test_material_over_delivery_warning_rendered(self):
        from django.template.loader import render_to_string
        from django.test import RequestFactory
        from apps.projects.forms import ProjectMaterialForm

        form = ProjectMaterialForm(data={
            "material_name": "Copper Pipe",
            "unit": "meter",
            "required_qty": "10.00",
            "received_qty": "15.00",
            "remarks": "Buffer stock",
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(bool(form.over_delivery_warning))

        rf = RequestFactory()
        req = rf.get("/")
        req.user = self.admin
        html = render_to_string(
            "projects/material_form.html",
            {"form": form, "project": self.project},
            request=req,
        )
        self.assertIn(form.over_delivery_warning, html)

    def _get_or_create_project_perm(self, action_code, action_name=None):
        from apps.accounts.models import Module, Action, Permission
        mod, _ = Module.objects.get_or_create(code="projects", defaults={"name": "Projects"})
        act, _ = Action.objects.get_or_create(
            code=action_code,
            defaults={"name": action_name or action_code.title()},
        )
        perm, _ = Permission.objects.get_or_create(
            codename=f"projects.{action_code}",
            defaults={"module": mod, "action": act, "name": f"{action_code.title()} Projects"},
        )
        return perm

    def test_revoked_admin_gantt_import_blocked_and_legitimate_allowed(self):
        from apps.accounts.engine import PermissionEngine
        from apps.accounts.models import (
            DataScope,
            Role,
            RolePermission,
            UserPermissionOverride,
            UserRoleAssignment,
        )
        from apps.projects.services.gantt_import import check_gantt_import_permission

        perm_view = self._get_or_create_project_perm("view")
        perm_add = self._get_or_create_project_perm("add")
        perm_edit = self._get_or_create_project_perm("edit")

        admin_role = Role.objects.create(code="project_admin_test", name="Project Admin Test", is_active=True)
        for perm in (perm_view, perm_add, perm_edit):
            RolePermission.objects.create(role=admin_role, permission=perm, data_scope=DataScope.GLOBAL)

        non_super_admin = User.objects.create_user(
            email="non_super_admin@example.com",
            password="AdminPass123!",
            role="admin",
        )
        UserRoleAssignment.objects.create(user=non_super_admin, role=admin_role)

        import_url = reverse("projects:project_gantt_import", kwargs={"pk": self.project.pk})

        # Legitimate non-superuser admin with RBAC grants can access Gantt import
        self._login(non_super_admin)
        self.assertTrue(check_gantt_import_permission(non_super_admin, self.project))
        self.assertEqual(self.client.get(import_url).status_code, 200)

        # Explicitly revoking projects.edit blocks Gantt import despite role='admin'
        ov_edit = UserPermissionOverride.objects.create(
            user=non_super_admin, permission=perm_edit, is_granted=False
        )
        PermissionEngine.invalidate_user_cache(non_super_admin)
        self.assertFalse(check_gantt_import_permission(non_super_admin, self.project))
        self.assertEqual(self.client.get(import_url).status_code, 403)
        self.assertEqual(self.client.post(import_url, {}).status_code, 403)

        # Restoring projects.edit and revoking projects.add also blocks Gantt import
        ov_edit.delete()
        UserPermissionOverride.objects.create(
            user=non_super_admin, permission=perm_add, is_granted=False
        )
        PermissionEngine.invalidate_user_cache(non_super_admin)
        self.assertFalse(check_gantt_import_permission(non_super_admin, self.project))
        self.assertEqual(self.client.get(import_url).status_code, 403)
        self.assertEqual(self.client.post(import_url, {}).status_code, 403)

        # Superuser policy remains preserved
        self._login(self.admin)
        self.assertTrue(check_gantt_import_permission(self.admin, self.project))
        self.assertEqual(self.client.get(import_url).status_code, 200)

    def test_revoked_pm_unassigned_task_completion_blocked_and_legitimate_preserved(self):
        from apps.accounts.engine import PermissionEngine
        from apps.accounts.models import UserPermissionOverride
        from apps.projects.scoping import get_scoped_project_task_queryset

        perm_view = self._get_or_create_project_perm("view")
        perm_edit = self._get_or_create_project_perm("edit")

        pm_user = User.objects.create_user(
            email="pm_revoked@example.com",
            password="PmPass123!",
            role="staff",
        )
        pm_emp = EmployeeProfile.objects.create(
            user=pm_user,
            full_name="Paula PM",
            employee_id="EMP-PM-01",
            phone="01700000099",
            joined_date=date(2025, 1, 1),
            is_active=True,
            is_project_manager=True,
        )
        self.project.project_managers.add(pm_emp)

        unassigned_task = ProjectTask.objects.create(
            project=self.project,
            order=10,
            activity="Unassigned Commissioning",
            responsible_person=None,
            status="Not Started",
            progress_percent=0,
        )
        pm_assigned_task = ProjectTask.objects.create(
            project=self.project,
            order=11,
            activity="PM Assigned Commissioning",
            responsible_person=pm_emp,
            status="Not Started",
            progress_percent=0,
        )

        # Grant projects.view, revoke projects.edit for PM
        UserPermissionOverride.objects.create(user=pm_user, permission=perm_view, is_granted=True)
        ov_edit = UserPermissionOverride.objects.create(user=pm_user, permission=perm_edit, is_granted=False)
        PermissionEngine.invalidate_user_cache(pm_user)

        # Revoked PM can still view authorized tasks
        self.assertTrue(get_scoped_project_task_queryset(pm_user, action="view").filter(pk=unassigned_task.pk).exists())

        # Revoked PM cannot mutate unassigned task progress (403)
        self._login(pm_user)
        unassigned_url = reverse("projects:staff_task_complete", kwargs={"pk": unassigned_task.pk})
        resp_unassigned = self.client.post(unassigned_url, {"progress_percent": 100, "note": "Bypass"})
        self.assertEqual(resp_unassigned.status_code, 403)
        unassigned_task.refresh_from_db()
        self.assertEqual(unassigned_task.progress_percent, 0)
        self.assertEqual(unassigned_task.status, "Not Started")

        # Revoked PM cannot approve/reject task progress (403)
        approve_url = reverse("projects:task_approve_api", kwargs={"pk": self.task2.pk})
        self.assertEqual(self.client.post(approve_url, {"action": "approve"}).status_code, 403)

        # Revoked PM assigned to task submits for review instead of direct completion
        pm_assigned_url = reverse("projects:staff_task_complete", kwargs={"pk": pm_assigned_task.pk})
        resp_pm_assigned = self.client.post(pm_assigned_url, {"progress_percent": 100, "note": "Submitted"})
        self.assertEqual(resp_pm_assigned.status_code, 200)
        pm_assigned_task.refresh_from_db()
        self.assertEqual(pm_assigned_task.status, "Under Review")
        self.assertEqual(pm_assigned_task.progress_percent, 0)
        self.assertEqual(pm_assigned_task.pending_progress_percent, 100)

        # Legitimate assigned-employee submission preserved
        self._login(self.staff)
        emp_task_url = reverse("projects:staff_task_complete", kwargs={"pk": self.task2.pk})
        resp_emp = self.client.post(emp_task_url, {"progress_percent": 80, "note": "Work done"})
        self.assertEqual(resp_emp.status_code, 200)
        self.task2.refresh_from_db()
        self.assertEqual(self.task2.status, "Under Review")
        self.assertEqual(self.task2.pending_progress_percent, 80)

        # Legitimate PM (without revocation) can complete unassigned task directly
        ov_edit.delete()
        PermissionEngine.invalidate_user_cache(pm_user)
        self._login(pm_user)
        resp_pm_ok = self.client.post(unassigned_url, {"progress_percent": 100, "note": "PM completed"})
        self.assertEqual(resp_pm_ok.status_code, 200)
        unassigned_task.refresh_from_db()
        self.assertEqual(unassigned_task.status, "Completed")
        self.assertEqual(unassigned_task.progress_percent, 100)

        # Superuser policy preserved on unassigned task
        unassigned_task2 = ProjectTask.objects.create(
            project=self.project,
            order=12,
            activity="Superuser Task",
            responsible_person=None,
            status="Not Started",
            progress_percent=0,
        )
        self._login(self.admin)
        su_url = reverse("projects:staff_task_complete", kwargs={"pk": unassigned_task2.pk})
        self.assertEqual(self.client.post(su_url, {"progress_percent": 100}).status_code, 200)
        unassigned_task2.refresh_from_db()
        self.assertEqual(unassigned_task2.status, "Completed")
        self.assertEqual(unassigned_task2.progress_percent, 100)

