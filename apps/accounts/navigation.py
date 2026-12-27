"""Single source of truth for application navigation.

Sidebar, pinned menus and active-page detection are all derived from
``ADMIN_NAV`` / ``STAFF_NAV``. To add a page, add one ``NavItem`` here.

* ``permission`` is the RBAC codename the target view enforces, or
  ``AUTHENTICATED`` for pages every signed-in user may open.
* ``match`` lists URL-name prefixes (``'employees:department_'``) that belong to
  the item, so detail pages highlight their parent. The longest prefix wins.
* ``manage`` marks pages that change records of other people: the permission
  with scope OWN is self-service and does not open them.
* ``rbac`` names the menu code in ``HIERARCHY_DEFINITION`` when it differs from
  ``key``.
* ``section`` is the heading a top-level entry stands under and ``tone`` the
  colour of its icon (``.ft-sidebar [data-tone]`` in source.css).
"""
from dataclasses import dataclass, replace
from typing import Optional, Tuple

from django.urls import NoReverseMatch, Resolver404, resolve, reverse

AUTHENTICATED = 'authenticated'
MY_PROJECTS = 'my_projects'  # project access or an active project-manager profile
MAX_TOP_LEVEL = 9
MAX_CHILDREN = 7


@dataclass(frozen=True)
class NavItem:
    key: str
    label: str
    icon: str
    url_name: str = ''
    permission: str = ''
    match: Tuple[str, ...] = ()
    children: Tuple['NavItem', ...] = ()
    badge: str = ''
    search: str = ''
    query: str = ''
    rbac: str = ''
    pinnable: bool = True
    manage: bool = False
    section: str = ''
    tone: str = 'blue'

    @property
    def rbac_key(self):
        return self.rbac or self.key


def _i(key, label, icon, url_name, permission, *match, **extra):
    return NavItem(key, label, icon, url_name, permission, tuple(match), **extra)


def _g(key, label, icon, *children, **extra):
    return NavItem(key, label, icon, children=tuple(children), **extra)


ADMIN_NAV = (
    _i('dashboard', 'Home', 'house', 'admin_panel:dashboard', 'dashboard.view', 'dashboard',
       rbac='executive_dashboard', search='dashboard overview'),
    _g('crm', 'CRM', 'handshake',
       _i('crm_overview', 'Overview', 'gauge', 'crm:overview', 'crm.view', search='crm sales today'),
       _i('crm_leads', 'Leads', 'user-plus', 'crm:lead_list', 'crm.view', 'crm:lead_', badge='crm_leads',
          search='enquiry prospect'),
       _i('crm_pipeline', 'Pipeline', 'kanban', 'crm:pipeline', 'crm.view', 'crm:opportunity_', search='deals opportunities board'),
       _i('crm_accounts', 'Accounts', 'building-2', 'crm:account_list', 'crm.view', 'crm:account_', search='customers companies'),
       _i('crm_contacts', 'Contacts', 'contact', 'crm:contact_list', 'crm.view', 'crm:contact_', search='people phone'),
       _i('crm_quotations', 'Quotations', 'file-text', 'crm:quotation_list', 'crm_crm_quotations.view', 'crm:quotation_',
          search='quote boq offer'),
       _i('crm_service', 'AMC & Service', 'wrench', 'crm:service', 'crm_crm_service.view', 'crm:contract_', 'crm:visit_',
          'crm:ticket_', 'crm:survey_', search='maintenance contract ticket survey'),
       _i('crm_followups', 'Activities & Follow-ups', 'phone-call', 'crm:followups', 'crm.view', 'crm:activit', 'crm:followup',
          badge='crm_followups', search='reminder call log'),
       _i('crm_products', 'Products', 'package', 'crm:product_list', 'crm_crm_products.view', 'crm:product_',
          search='catalogue price model'),
       _i('crm_reports', 'CRM Reports', 'bar-chart-3', 'crm:reports', 'crm_crm_reports.view', 'crm:report',
          search='funnel forecast win loss'),
       section='Work', tone='orange'),
    _g('people', 'People', 'users-round',
       _i('employee_directory', 'Employee Directory', 'users', 'employees:employee_list', 'employees.view', 'employees:'),
       _i('new_employee', 'New Employee', 'user-plus', 'employees:employee_add', 'employees.add',
          'employees:employee_wizard', rbac='employee_add', search='add onboard wizard'),
       _i('departments', 'Departments', 'building', 'employees:department_list', 'employees.view', 'employees:department_'),
       _i('designations', 'Designations', 'id-card', 'employees:designation_list', 'employees.view', 'employees:designation_'),
       _i('branches', 'Branches', 'map-pin', 'branches:branch_list', 'branches.view', 'branches:branch_',
          rbac='branch_list', search='office location geofence'),
       _i('org_chart', 'Org Chart', 'network', 'employees:org_chart', 'employees.view',
          'employees:delegation_', search='hierarchy delegation'),
       _i('assets', 'Assets', 'laptop', 'employees:asset_list', 'employees.view', 'employees:asset_',
          rbac='hardware_assets', search='hardware laptop'),
       section='Work', tone='violet'),
    _g('attendance', 'Attendance & Leave', 'calendar-clock',
       _i('live_attendance', 'Live Attendance', 'radio', 'admin_panel:live_attendance', 'attendance.view'),
       _i('attendance_logs', 'Attendance Logs', 'file-text', 'admin_panel:attendance_list', 'attendance.view',
          'admin_panel:attendance_', 'admin_panel:expired_data'),
       _i('manual_attendance', 'Manual Entry', 'square-pen', 'admin_panel:manual_entry', 'attendance.add', manage=True),
       _i('attendance_requests', 'Correction Requests', 'clipboard-check', 'attendance:admin_requests', 'attendance.view',
          'attendance:admin_', search='forgot checkout correction'),
       _g('attendance_reports', 'Attendance Reports', 'bar-chart-2',
          _i('daily_report', 'Daily', 'file-text', 'admin_panel:reports_daily', 'reports.view'),
          _i('monthly_report', 'Monthly', 'calendar', 'admin_panel:reports_monthly', 'reports.view'),
          _i('absence_report', 'Absence', 'user-minus', 'admin_panel:reports_absent', 'reports.view',
             'admin_panel:reports_absent')),
       _g('leave', 'Leave', 'calendar-off',
          _i('leave_requests', 'Leave Requests', 'clipboard-check', 'leave:admin_dashboard', 'leave.view',
             'leave:', 'admin_panel:leave_', badge='pending_leave', rbac='leave_requests_admin'),
          _i('leave_types', 'Leave Types', 'list', 'leave:admin_leave_types', 'leave.view', 'leave:admin_leave_type'),
          _i('leave_balance', 'Leave Balances', 'award', 'leave:admin_balances', 'leave.view', 'leave:admin_balance',
             rbac='leave_balances')),
       _g('schedule', 'Schedule', 'calendar',
          _i('calendar', 'Calendar', 'calendar', 'schedule:month_view', 'schedule.view', 'schedule:', rbac='calendar_view'),
          _i('shift_schedule', 'Shifts', 'clock', 'schedule:shift_schedule', 'schedule.view', 'schedule:shift_'),
          _i('holidays', 'Holidays', 'sun', 'branches:holiday_list', 'branches.view', 'branches:holiday_',
             rbac='holiday_calendar')),
       section='Work', tone='teal'),
    _g('projects', 'Projects & Tasks', 'folder-kanban',
       _i('all_projects', 'Projects', 'briefcase', 'projects:project_list', 'projects.view', 'projects:'),
       _i('team_tasks', 'Team Tasks', 'list-checks', 'projects:global_task_list', 'projects.view',
          'projects:global_task_', rbac='global_task_list'),
       _i('my_tasks', 'My Tasks', 'check-square', 'staff:my_tasks', AUTHENTICATED),
       _i('project_planner', 'Gantt Planner', 'align-left', 'projects:project_gantt_global', 'projects.view',
          rbac='all_projects', search='timeline gantt'),
       _i('task_templates', 'Task Templates', 'clipboard-list', 'projects:template_list', 'projects.view',
          'projects:template_'),
       _i('project_types', 'Project Types', 'tag', 'projects:project_type_list', 'projects.view',
          'projects:project_type_'),
       section='Work', tone='indigo'),
    _g('finance', 'Finance', 'wallet',
       _i('payroll_runs', 'Payroll Runs', 'credit-card', 'payroll:payroll_run_list', 'payroll.view', 'payroll:'),
       _g('salary', 'Salary Setup', 'sliders-horizontal',
          _i('salary_components', 'Components', 'blocks', 'payroll:salary_components', 'payroll.view',
             'payroll:salary_component'),
          _i('salary_structures', 'Structures', 'layers', 'payroll:salary_structures', 'payroll.view',
             'payroll:salary_structure'),
          _i('employee_salary_setup', 'Employee Salaries', 'user-check', 'payroll:employee_salary_setup', 'payroll.view'),
          _i('payment_destinations', 'Payment Destinations', 'landmark', 'payroll:payment_destinations', 'payroll.view',
             'payroll:payment_destination')),
       _i('expenses', 'Expenses', 'receipt', 'expense:admin_expense_list', 'expense.view', 'expense:',
          badge='pending_expense', rbac='admin_expenses'),
       _i('payroll_reports', 'Payroll Reports', 'file-bar-chart', 'payroll:reports_hub', 'payroll.view',
          'payroll:bank_report', 'payroll:cash_report', 'payroll:payroll_register', rbac='payroll_register'),
       _i('my_payslips', 'My Payslips', 'file-text', 'payroll:my_payslips', AUTHENTICATED),
       section='Work', tone='green'),
    _i('reports_hub', 'Reports & Analytics', 'chart-pie', 'admin_panel:reports_main', 'reports.view',
       'admin_panel:reports_', 'employees:reports', rbac='analytics_hub', section='Insights', tone='amber'),
    _g('ai_workspace', 'AI Workspace', 'sparkles',
       _i('ai_assistant', 'Assistant', 'message-square', 'admin_panel:ai_assistant', 'dashboard.view'),
       _i('ai_attendance_insights', 'Attendance Insights', 'clock', 'admin_panel:ai_attendance_insights', 'dashboard.view'),
       _i('ai_project_insights', 'Project Insights', 'briefcase', 'admin_panel:ai_project_insights', 'dashboard.view'),
       _i('ai_payroll_insights', 'Payroll Insights', 'wallet', 'admin_panel:ai_payroll_insights', 'dashboard.view'),
       _i('ai_smart_reports', 'Smart Reports', 'file-bar-chart', 'admin_panel:ai_smart_reports', 'dashboard.view'),
       section='Insights', tone='pink'),
    _g('settings', 'Settings', 'settings',
       _i('company_settings', 'Company Profile', 'building-2', 'settings:company', 'settings.view', 'tenants:',
          'settings:home', search='logo address currency date format tin bin'),
       _g('work_rules', 'Work Rules', 'calendar-clock',
          _i('schedule_settings', 'Office Schedule', 'calendar-clock', 'admin_panel:schedule_settings', 'settings.view',
             'admin_panel:schedule_', search='working hours late grace geofence attendance policy'),
          _i('payroll_configuration', 'Payroll Rules', 'wallet', 'payroll:payroll_configuration', 'payroll.view',
             'payroll:payroll_configuration', search='overtime deduction')),
       _i('crm_settings', 'CRM', 'target', 'settings:crm', 'crm_crm_settings.view', 'settings:crm', 'settings:integrations',
          search='business unit stage pipeline discount inbound website key'),
       _i('role_list', 'Roles & Access', 'key-round', 'admin_panel:role_list', 'accounts.view', 'admin_panel:role_',
          search='rbac permission matrix'),
       _g('security', 'Security', 'shield-check',
          _i('sign_in_rules', 'Sign-in & Passwords', 'lock', 'settings:security', 'accounts.view',
             search='password lockout session ip network'),
          _i('security_policies', 'Role Security', 'shield-check', 'accounts:admin_security_policies', 'accounts.view',
             'accounts:admin_', search='mfa idle timeout login activity')),
       _g('connections', 'Connections', 'plug',
          _i('email_settings', 'Email & Notifications', 'mail', 'settings:notifications', 'settings.view',
             search='smtp reminder digest'),
          _i('ai_settings', 'AI Providers', 'sparkles', 'admin_panel:ai_settings', 'settings.view',
             'admin_panel:ai_settings', search='gemini api key')),
       _g('data', 'Data & Audit', 'database-backup',
          _i('backup_list', 'Backups', 'database-backup', 'backups:backup_list', 'settings.edit', 'backups:',
             rbac='system_backups', search='google drive export restore'),
          _i('scheduled_jobs', 'Scheduled Jobs', 'clock', 'settings:jobs', 'settings.view', 'settings:jobs',
             rbac='company_settings', search='cron scheduler'),
          _i('activity_logs', 'Activity Log', 'history', 'audit:activity_list', 'audit.view', 'audit:'),
          _i('trash', 'Trash', 'trash-2', 'audit:trash_list', 'audit.view', 'audit:trash_', rbac='trash_bin')),
       section='System', tone='slate'),
)

STAFF_NAV = (
    _i('staff_home', 'Home', 'house', 'staff:home', AUTHENTICATED, search='dashboard'),
    _i('staff_check_in', 'Check In / Out', 'clock', 'staff:check_in', AUTHENTICATED, section='My day', tone='teal'),
    _i('staff_attendance', 'Attendance History', 'calendar-check', 'staff:attendance', AUTHENTICATED,
       section='My day', tone='violet'),
    _i('staff_field_visit', 'Field Visit', 'map-pin', 'staff:field_visit', AUTHENTICATED, section='My day', tone='orange'),
    _i('staff_tasks', 'My Tasks', 'check-square', 'staff:my_tasks', AUTHENTICATED, badge='pending_tasks',
       section='My day', tone='indigo'),
    *(item for item in ADMIN_NAV if item.key == 'crm'),  # sales people and engineers work in the staff shell
    _i('staff_projects', 'My Projects', 'folder-kanban', 'staff:my_projects', MY_PROJECTS, 'staff:my_project',
       section='Work', tone='indigo'),
    _i('staff_leave', 'My Leaves', 'calendar-off', 'leave:staff_dashboard', 'leave.view', 'leave:staff_',
       section='Requests & pay', tone='pink'),
    _i('staff_expenses', 'Expenses', 'receipt', 'expense:staff_expense_list', 'expense.view', 'expense:staff_',
       section='Requests & pay', tone='amber'),
    _i('staff_payslips', 'My Payslips', 'file-text', 'payroll:my_payslips', AUTHENTICATED, search='salary',
       section='Requests & pay', tone='green'),
    _i('staff_profile', 'My Profile', 'user', 'staff:profile', AUTHENTICATED, section='Account', tone='slate'),
    _i('staff_security', 'Security', 'shield', 'accounts:security_settings', AUTHENTICATED, search='password mfa pin',
       section='Account', tone='slate'),
)

# Filtered shortcuts that can be pinned but are not separate sidebar pages.
SHORTCUTS = (
    _i('active_projects', 'Active Projects', 'folder', 'projects:project_list', 'projects.view',
       query='?status=active', rbac='all_projects'),
    _i('completed_projects', 'Completed Projects', 'folder-check', 'projects:project_list', 'projects.view',
       query='?status=completed', rbac='all_projects'),
    _i('task_board', 'Task Board', 'grid', 'projects:global_task_list', 'projects.view',
       query='?view=kanban', rbac='global_task_list'),
    _i('employee_report', 'Employee Report', 'user', 'admin_panel:reports_main', 'reports.view', rbac='analytics_hub'),
)


def iter_pages(items):
    """Every linkable item, depth first."""
    for item in items:
        if item.url_name:
            yield item
        yield from iter_pages(item.children)


def nav_for_shell(shell):
    return STAFF_NAV if shell == 'staff' else ADMIN_NAV


def user_can_open(user, item) -> bool:
    if not user or not user.is_authenticated:
        return False
    if item.permission == AUTHENTICATED or user.is_superuser:
        return True
    if item.permission == MY_PROJECTS:
        from apps.accounts.permissions import user_can_access_my_projects
        return user_can_access_my_projects(user)
    from apps.accounts.engine import PermissionEngine
    from apps.accounts.rbac_models import DataScope
    result = PermissionEngine.evaluate(user, item.permission)
    return result.allowed and not (item.manage and result.data_scope == DataScope.OWN)


def item_url(item) -> str:
    try:
        return reverse(item.url_name) + item.query
    except NoReverseMatch:
        return ''


def active_key(items, view_name) -> Optional[str]:
    """Exact URL name first, then the longest matching prefix."""
    if not view_name:
        return None
    best, best_length = None, 0
    for item in iter_pages(items):
        if item.url_name == view_name:
            return item.key
        for prefix in item.match:
            if view_name.startswith(prefix) and len(prefix) > best_length:
                best, best_length = item.key, len(prefix)
    return best


def visible_items(items, user):
    """Drop pages the user may not open, then groups left empty."""
    result = []
    for item in items:
        if item.children:
            children = visible_items(item.children, user)
            if children:
                result.append(replace(item, children=tuple(children)))
        elif user_can_open(user, item):
            result.append(item)
    return result


def build_navigation(user, shell='admin', view_name='', badges=None, pinned=()):
    """Render-ready tree containing only what ``user`` may see."""
    current = active_key(nav_for_shell(shell), view_name)
    badges = badges or {}

    def render(item):
        children = [render(child) for child in item.children]
        return {
            'key': item.key, 'label': item.label, 'icon': item.icon,
            'url': item_url(item) if item.url_name else '',
            'children': children,
            'active': item.key == current or any(child['active'] for child in children),
            'badge': (badges.get(item.badge) or 0) + sum(child['badge'] for child in children),
            'search': item.search, 'section': item.section, 'tone': item.tone,
            'pinned': item.key in pinned,
            'pinnable': item.pinnable and shell == 'admin' and not item.children,
        }

    return [render(item) for item in _visible_for(user, shell)]


def pinnable_items():
    return {item.key: item for item in (*iter_pages(ADMIN_NAV), *SHORTCUTS) if item.pinnable}


def view_name_for_path(path) -> str:
    try:
        return resolve(path).view_name or ''
    except Resolver404:
        return ''


def _visible_for(user, shell):
    """Permission-filtered tree, cached briefly per user (permission changes bump the version)."""
    from django.conf import settings
    from django.core.cache import cache

    key = f'nav:v3:{shell}:{user.pk}:{getattr(user, "rbac_version", 0)}'
    items = cache.get(key)
    if items is None:
        items = visible_items(nav_for_shell(shell), user)
        cache.set(key, items, getattr(settings, 'RBAC_CACHE_TIMEOUT', 30))
    return items


def pinned_navigation(user):
    """The user's pins, in the order they were added, that they may still open."""
    from apps.audit.models import PinnedMenuItem

    items = pinnable_items()
    pins = []
    for key in PinnedMenuItem.objects.filter(user=user).order_by('pk').values_list('menu_key', flat=True):
        item = items.get(key)
        if item and user_can_open(user, item):
            pins.append({'key': key, 'label': item.label, 'icon': item.icon, 'url': item_url(item)})
    return pins
