from django.core.management.base import BaseCommand
from django.contrib.auth import get_user_model
from django.utils import timezone
from apps.accounts.models import Module, Action, Permission, Role, RolePermission, UserRoleAssignment, DataScope
from apps.accounts.rbac_registry import RBACRegistryService

User = get_user_model()

OPERATE = ('view', 'add', 'edit', 'update', 'approve', 'export')
READ = ('view', 'export')
WORK = ('view', 'add', 'edit', 'update')

# Keys are RBAC module prefixes; sub-menus of a module follow it.
ROLE_PRESETS = {
    'hr': {
        'name': 'HR', 'description': 'People, attendance and leave for the whole company.', 'scope': DataScope.COMPANY,
        'modules': {'employees': OPERATE, 'attendance': OPERATE, 'leave': OPERATE, 'schedule': OPERATE,
                    'branches': READ, 'reports': READ, 'dashboard': ('view',)},
    },
    'finance': {
        'name': 'Finance', 'description': 'Payroll and expense processing.', 'scope': DataScope.COMPANY,
        'modules': {'payroll': OPERATE, 'expense': OPERATE, 'reports': READ, 'dashboard': ('view',)},
    },
    'sales_executive': {
        'name': 'Sales Executive', 'description': 'Own leads, deals and quotations.', 'scope': DataScope.OWN,
        'modules': {'crm': WORK, 'crm_crm_products': ('view',), 'crm_crm_service': ('view', 'add'),
                    'crm_crm_reports': ('view',), 'crm_crm_settings': ()},
    },
    'sales_manager': {
        'name': 'Sales Manager', 'description': "The team's sales, approvals and exports.", 'scope': DataScope.TEAM,
        'modules': {'crm': (*OPERATE, 'delete'), 'crm_crm_settings': ()},
    },
    'service_engineer': {
        'name': 'Service Engineer', 'description': 'Own site surveys, AMC visits and tickets.', 'scope': DataScope.OWN,
        'modules': {'crm_crm_service': ('view', 'edit', 'update')},
    },
    'crm_admin': {
        'name': 'CRM Administrator', 'description': 'All CRM data and CRM settings.', 'scope': DataScope.COMPANY,
        'modules': {'crm': (*OPERATE, 'delete')},
    },
}


class Command(BaseCommand):
    help = "Bootstrap default RBAC modules, actions, permissions, and protected System Owner role"

    def handle(self, *args, **options):
        # 1. Sync through canonical RBAC registry
        stats = RBACRegistryService.sync_database()

        # 2. Seed standard active RBAC roles
        default_roles = [
            {
                'code': 'admin',
                'name': 'Administrator',
                'description': 'Full operational administrative access across organization modules.',
                'is_active': True,
            },
            {
                'code': 'manager',
                'name': 'Branch Manager',
                'description': 'Branch and department supervisory access over team activities and approvals.',
                'is_active': True,
            },
            {
                'code': 'staff',
                'name': 'Staff',
                'description': 'Standard employee access for self-service attendance, leave, tasks, and profile.',
                'is_active': True,
            },
        ]
        created_or_updated_roles = {}
        for r_info in default_roles:
            role_obj, _ = Role.objects.update_or_create(
                code=r_info['code'],
                defaults={
                    'name': r_info['name'],
                    'description': r_info['description'],
                    'is_active': True,
                }
            )
            created_or_updated_roles[r_info['code']] = role_obj

        # Ensure any legacy 'employee' role is also active
        Role.objects.filter(code='employee').update(is_active=True)

        # 3. Assign superusers to System Owner and Admin roles
        sys_owner = Role.objects.filter(code='system_owner').first()
        admin_role = created_or_updated_roles.get('admin') or Role.objects.filter(code='admin').first()
        manager_role = created_or_updated_roles.get('manager') or Role.objects.filter(code='manager').first()
        staff_role = created_or_updated_roles.get('staff') or Role.objects.filter(code='staff').first()

        superusers = User.objects.filter(is_superuser=True)
        if sys_owner:
            for su in superusers:
                UserRoleAssignment.objects.get_or_create(user=su, role=sys_owner)
                if admin_role:
                    UserRoleAssignment.objects.get_or_create(user=su, role=admin_role)

        # 4. Populate production-ready default matrix permissions for saved roles
        special = [codename for codename, _ in RBACRegistryService.SPECIAL_PERMISSIONS]
        all_perms = list(Permission.objects.exclude(codename__in=special).select_related('module', 'action'))
        new_ids = stats['new_permission_ids']

        def defaults_for(role):
            return RBACRegistryService.grantable_defaults(role, all_perms, new_ids)
        
        # Matrix rules definition:
        # Admin: All permissions across all modules at COMPANY/GLOBAL scope
        if admin_role:
            for p in defaults_for(admin_role):
                RolePermission.objects.get_or_create(
                    role=admin_role,
                    permission=p,
                    defaults={'data_scope': DataScope.COMPANY}
                )

        # Manager: Supervisory operational access (Branch scope)
        # Full add/edit/update on attendance, leave, schedule, projects, tasks, employees directory
        # View/edit on payroll runs, expense review. Exclude core accounts security & destructive admin actions.
        if manager_role:
            for p in defaults_for(manager_role):
                code = p.codename
                mod_code = p.module.code
                is_destructive = p.action.is_destructive
                
                # Exclude administrative security & system credentials
                if mod_code.startswith('accounts'):
                    continue
                
                # Attendance, Leave, Projects, Tasks, Schedule, Employees: grant non-destructive or operational
                if any(mod_code.startswith(m) for m in ['attendance', 'leave', 'schedule', 'projects', 'tasks', 'employees', 'branches']):
                    # Managers can manage these with BRANCH scope
                    RolePermission.objects.get_or_create(
                        role=manager_role,
                        permission=p,
                        defaults={'data_scope': DataScope.BRANCH}
                    )
                elif any(mod_code.startswith(m) for m in ['payroll', 'expense', 'dashboard', 'ai_workspace']):
                    # Read/process permissions without raw record deletion
                    if not is_destructive:
                        RolePermission.objects.get_or_create(
                            role=manager_role,
                            permission=p,
                            defaults={'data_scope': DataScope.BRANCH}
                        )

        # Staff & Employee: Self-service capabilities (OWN / TEAM scope)
        # Attendance self check-in, Leave self-apply, Project/Task view & update own, Profile view
        self_service_roles = [r for r in [staff_role, Role.objects.filter(code='employee').first()] if r]
        for s_role in self_service_roles:
            for p in defaults_for(s_role):
                code = p.codename
                mod_code = p.module.code
                act_code = p.action.code

                # Exclude destructive permissions for staff
                if p.action.is_destructive:
                    continue

                # Attendance: check-in/out, punch requests, view status
                if mod_code.startswith('attendance'):
                    if any(k in mod_code for k in ['attendance_operations', 'attendance_requests', 'live_attendance', 'attendance']) and act_code in ['add', 'edit', 'update']:
                        RolePermission.objects.get_or_create(
                            role=s_role,
                            permission=p,
                            defaults={'data_scope': DataScope.OWN}
                        )
                # Leave: submit leave applications, view balances
                elif mod_code.startswith('leave'):
                    if act_code in ['add', 'edit', 'update'] and 'admin' not in mod_code:
                        RolePermission.objects.get_or_create(
                            role=s_role,
                            permission=p,
                            defaults={'data_scope': DataScope.OWN}
                        )
                # Projects: view only for staff/employee (never projects.add / projects.edit / projects.delete)
                elif mod_code.startswith('projects'):
                    if act_code == 'view':
                        RolePermission.objects.get_or_create(
                            role=s_role,
                            permission=p,
                            defaults={'data_scope': DataScope.TEAM}
                        )
                # Tasks: collaborate on assigned tasks
                elif mod_code.startswith('tasks'):
                    if act_code in ['view', 'edit', 'update']:
                        RolePermission.objects.get_or_create(
                            role=s_role,
                            permission=p,
                            defaults={'data_scope': DataScope.TEAM}
                        )
                # Expense: submit claims and follow them
                elif mod_code.startswith('expense'):
                    if act_code in ['view', 'add', 'edit', 'update'] and 'admin' not in mod_code:
                        RolePermission.objects.get_or_create(
                            role=s_role,
                            permission=p,
                            defaults={'data_scope': DataScope.OWN}
                        )
                # Schedules & Calendar: view schedule
                elif mod_code.startswith('schedule'):
                    if act_code == 'view':
                        RolePermission.objects.get_or_create(
                            role=s_role,
                            permission=p,
                            defaults={'data_scope': DataScope.OWN}
                        )
                # Dashboard: overview
                elif mod_code.startswith('dashboard'):
                    if act_code in ['edit', 'update']:
                        RolePermission.objects.get_or_create(
                            role=s_role,
                            permission=p,
                            defaults={'data_scope': DataScope.OWN}
                        )

        # Department presets. Nobody is assigned automatically: an administrator grants them.
        for code, preset in ROLE_PRESETS.items():
            role, _ = Role.objects.get_or_create(
                code=code, defaults={'name': preset['name'], 'description': preset['description'], 'is_active': True})
            for p in defaults_for(role):
                actions = preset['modules'].get(p.module.code.split('_')[0] if p.module.code not in preset['modules'] else p.module.code)
                if actions and p.action.code in actions:
                    RolePermission.objects.get_or_create(role=role, permission=p, defaults={'data_scope': preset['scope']})

        # After the wider grants above, which get_or_create leaves alone.
        for role in Role.objects.filter(code__in=RBACRegistryService.SELF_SERVICE_ROLES):
            for p in defaults_for(role):
                if p.codename in (*RBACRegistryService.SELF_SERVICE_PERMISSIONS, *RBACRegistryService.EVERYBODY_PERMISSIONS):
                    RolePermission.objects.get_or_create(role=role, permission=p, defaults={'data_scope': DataScope.OWN})

        Role.objects.filter(defaults_applied_at__isnull=True, code__in=[
            'system_owner', 'super_admin', 'admin', 'manager', 'project_manager', 'staff', 'employee', *ROLE_PRESETS,
        ]).update(defaults_applied_at=timezone.now())

        # 5. Give users without any role the one matching user.role
        assigned_count = 0
        for u in User.objects.filter(role_assignments__isnull=True):
            target_role = None
            if u.role == 'admin':
                target_role = admin_role
            elif u.role == 'manager':
                target_role = manager_role
            elif u.role in ('staff', 'employee'):
                target_role = staff_role

            if target_role:
                _, created = UserRoleAssignment.objects.get_or_create(user=u, role=target_role)
                if created:
                    assigned_count += 1

        self.stdout.write(self.style.SUCCESS(
            f"Successfully bootstrapped RBAC engine: {Module.objects.count()} modules, {Action.objects.count()} actions, "
            f"{Permission.objects.count()} permissions, {Role.objects.count()} roles ({Role.objects.filter(is_active=True).count()} active), "
            f"{RolePermission.objects.count()} total matrix role permissions populated, "
            f"and backfilled {assigned_count} user role assignments."
        ))
