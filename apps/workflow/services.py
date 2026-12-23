from django.utils import timezone
from django.db.models import Q
from apps.workflow.models import WorkflowDelegation, WorkflowAction, WorkflowStep
from apps.notifications.dispatch import log_activity

def resolve_approver(step, workflow_instance, target_date=None):
    """
    Checks active delegations for the expected approver of a step.
    Precedence order:
    1. WorkflowDelegation (specific workflow_code first, then global)
    2. ManagerDelegation (org-level manager delegation fallback)
    3. Dynamically resolved expected approver (for reporting_manager) or None (for static_role)
    """
    if not target_date:
        target_date = timezone.localdate()

    if getattr(step, 'approver_resolution_type', 'static_role') == 'reporting_manager':
        expected_approver = None
        initiator = workflow_instance.initiated_by
        if initiator:
            from apps.employees.models import Employee
            employee = Employee.objects.filter(user=initiator).first()
            if employee and employee.reporting_manager:
                expected_approver = employee.reporting_manager.user
        
        # Fallback to configured static role if no reporting manager
        if not expected_approver:
            from django.contrib.auth import get_user_model
            User = get_user_model()
            expected_approver = User.objects.filter(role=step.approver_role, is_active=True).first()

        if expected_approver:
            # 1. Check active WorkflowDelegation for this expected approver
            delegations = WorkflowDelegation.objects.filter(
                from_user=expected_approver,
                is_active=True,
                start_date__lte=target_date,
                end_date__gte=target_date,
            )
            w_code = workflow_instance.definition.code
            del_obj = delegations.filter(workflow_code=w_code).first()
            if not del_obj:
                del_obj = delegations.filter(workflow_code='').first()
            
            if del_obj:
                return del_obj.to_user

            # 2. Check active ManagerDelegation fallback for expected approver's Employee record
            from apps.employees.models import ManagerDelegation
            mgr_del = ManagerDelegation.objects.filter(
                manager__user=expected_approver,
                is_active=True,
                start_date__lte=target_date,
                end_date__gte=target_date,
            ).select_related('delegate_to__user').first()

            if mgr_del and mgr_del.delegate_to and mgr_del.delegate_to.user:
                return mgr_del.delegate_to.user

            return expected_approver
        return None

    else:
        # Legacy static role behavior
        # Find active delegations from users with the matching step.approver_role
        delegations = WorkflowDelegation.objects.filter(
            from_user__role=step.approver_role,
            is_active=True,
            start_date__lte=target_date,
            end_date__gte=target_date,
        )
        
        # Specific workflow delegation takes precedence over global (empty workflow_code)
        w_code = workflow_instance.definition.code
        del_obj = delegations.filter(workflow_code=w_code).first()
        if not del_obj:
            del_obj = delegations.filter(workflow_code='').first()

        if del_obj:
            return del_obj.to_user

        # If no WorkflowDelegation, check ManagerDelegation for any user with this role
        from django.contrib.auth import get_user_model
        User = get_user_model()
        role_users = User.objects.filter(role=step.approver_role, is_active=True)
        from apps.employees.models import ManagerDelegation
        mgr_del = ManagerDelegation.objects.filter(
            manager__user__in=role_users,
            is_active=True,
            start_date__lte=target_date,
            end_date__gte=target_date,
        ).select_related('delegate_to__user').first()

        if mgr_del and mgr_del.delegate_to and mgr_del.delegate_to.user:
            return mgr_del.delegate_to.user

        return None

def record_action(instance, actor, action, note='', return_to_initiator=False):
    """
    Records a WorkflowAction for an instance.
    Checks if the action is done on behalf of a delegated user (WorkflowDelegation or ManagerDelegation).
    """
    from django.db import transaction
    from apps.workflow.models import WorkflowInstance, WorkflowStep
    
    with transaction.atomic():
        locked_instance = WorkflowInstance.objects.select_for_update().get(pk=instance.pk)
        if locked_instance.completed_at:
            raise ValueError("Workflow is already completed.")

        step = WorkflowStep.objects.filter(workflow=locked_instance.definition, step_number=locked_instance.current_step).first()

        delegated_by = None
        if action == 'cancel':
            from apps.accounts.engine import PermissionEngine
            is_cancel_authorized = (
                actor.is_superuser
                or actor == locked_instance.initiated_by
                or PermissionEngine.evaluate(actor, 'workflow.edit').allowed
            )
            if not is_cancel_authorized:
                from django.core.exceptions import PermissionDenied
                raise PermissionDenied("You do not have permission to cancel this workflow.")
        elif action in ('approve', 'reject', 'return'):
            if not step:
                from django.core.exceptions import PermissionDenied
                raise PermissionDenied("Current workflow step not found.")

            now_date = timezone.localdate()
            is_authorized = actor.is_superuser

            expected_approver = None
            if getattr(step, 'approver_resolution_type', 'static_role') == 'reporting_manager':
                initiator = locked_instance.initiated_by
                if initiator:
                    from apps.employees.models import Employee
                    employee = Employee.objects.filter(user=initiator).first()
                    if employee and employee.reporting_manager:
                        expected_approver = employee.reporting_manager.user

            if expected_approver and actor == expected_approver:
                is_authorized = True
            elif not expected_approver and actor.role == step.approver_role:
                is_authorized = True

            if expected_approver:
                # Check active delegation specifically from this expected_approver
                delegation = WorkflowDelegation.objects.filter(
                    to_user=actor,
                    from_user=expected_approver,
                    is_active=True,
                    start_date__lte=now_date,
                    end_date__gte=now_date,
                )
            else:
                # Legacy static role delegation check
                delegation = WorkflowDelegation.objects.filter(
                    to_user=actor,
                    from_user__role=step.approver_role,
                    is_active=True,
                    start_date__lte=now_date,
                    end_date__gte=now_date,
                )

            w_code = locked_instance.definition.code
            del_obj = delegation.filter(workflow_code=w_code).first()
            if not del_obj:
                del_obj = delegation.filter(workflow_code='').first()

            if del_obj:
                delegated_by = del_obj.from_user
                is_authorized = True
            elif expected_approver and actor != expected_approver:
                # Check ManagerDelegation fallback
                from apps.employees.models import ManagerDelegation
                mgr_del = ManagerDelegation.objects.filter(
                    manager__user=expected_approver,
                    delegate_to__user=actor,
                    is_active=True,
                    start_date__lte=now_date,
                    end_date__gte=now_date,
                ).first()
                if mgr_del:
                    delegated_by = expected_approver
                    is_authorized = True
            elif not expected_approver and actor.role != step.approver_role:
                from django.contrib.auth import get_user_model
                User = get_user_model()
                role_users = User.objects.filter(role=step.approver_role, is_active=True)
                from apps.employees.models import ManagerDelegation
                mgr_del = ManagerDelegation.objects.filter(
                    manager__user__in=role_users,
                    delegate_to__user=actor,
                    is_active=True,
                    start_date__lte=now_date,
                    end_date__gte=now_date,
                ).first()
                if mgr_del:
                    delegated_by = mgr_del.manager.user
                    is_authorized = True

            if not is_authorized and step.approver_permission and actor != locked_instance.initiated_by:
                from apps.accounts.engine import PermissionEngine
                is_authorized = PermissionEngine.evaluate(actor, step.approver_permission).allowed

            if not is_authorized:
                from django.core.exceptions import PermissionDenied
                raise PermissionDenied(f"User {actor} is not authorized for step {step.step_number}.")
        else:
            if not actor.is_superuser:
                from django.core.exceptions import PermissionDenied
                raise PermissionDenied(f"Unknown workflow action: {action}")

        # Create the action
        wf_action = WorkflowAction.objects.create(
            instance=locked_instance,
            step_number=locked_instance.current_step,
            actor=actor,
            action=action,
            note=note,
            delegated_by=delegated_by
        )

        # Process state transition if approved
        if action == 'approve':
            next_step = WorkflowStep.objects.filter(workflow=locked_instance.definition, step_number=locked_instance.current_step + 1).first()
            if next_step:
                locked_instance.current_step = next_step.step_number
                locked_instance.current_status = next_step.from_status
                if next_step.sla_hours:
                    locked_instance.sla_deadline = timezone.now() + timezone.timedelta(hours=next_step.sla_hours)
                else:
                    locked_instance.sla_deadline = None
            else:
                locked_instance.current_status = step.to_status
                locked_instance.completed_at = timezone.now()
                locked_instance.sla_deadline = None
            locked_instance.save()
        elif action == 'reject':
            locked_instance.current_status = 'rejected'
            locked_instance.completed_at = timezone.now()
            locked_instance.sla_deadline = None
            locked_instance.save()
        elif action == 'cancel':
            locked_instance.current_status = 'cancelled'
            locked_instance.completed_at = timezone.now()
            locked_instance.sla_deadline = None
            locked_instance.save()
        elif action == 'return' and step.allow_return:
            if return_to_initiator:
                locked_instance.current_status = 'returned'
                locked_instance.sla_deadline = None
            else:
                prev_step = WorkflowStep.objects.filter(workflow=locked_instance.definition, step_number=locked_instance.current_step - 1).first()
                if prev_step:
                    locked_instance.current_step = prev_step.step_number
                    locked_instance.current_status = prev_step.from_status
                    if prev_step.sla_hours:
                        locked_instance.sla_deadline = timezone.now() + timezone.timedelta(hours=prev_step.sla_hours)
                    else:
                        locked_instance.sla_deadline = None
                else:
                    locked_instance.current_status = 'returned'
                    locked_instance.sla_deadline = None
            locked_instance.save()

        # Sync back instance fields for the in-memory object passed by caller
        instance.current_step = locked_instance.current_step
        instance.current_status = locked_instance.current_status
        instance.completed_at = locked_instance.completed_at
        instance.sla_deadline = locked_instance.sla_deadline

        return wf_action

def cancel_workflow(instance, actor, reason=''):
    """
    Cancels a running workflow instance.
    Sets the status to 'cancelled', marks completion time, and logs a cancel action.
    """
    from apps.accounts.engine import PermissionEngine
    if actor != instance.initiated_by and not actor.is_superuser and not PermissionEngine.evaluate(actor, 'workflow.edit').allowed:
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("You do not have permission to cancel this workflow.")

    if instance.completed_at:
        raise ValueError("Cannot cancel a completed workflow.")

    return record_action(instance, actor, 'cancel', note=reason)

def escalate_instance(instance):
    """
    Escalates an active workflow instance that has breached its SLA deadline.
    Advances the instance's state to 'escalated' and sets up the escalation action.
    """
    step = WorkflowStep.objects.filter(workflow=instance.definition, step_number=instance.current_step).first()
    if not step or not step.escalation_role:
        return None

    from django.contrib.auth import get_user_model
    User = get_user_model()
    system_user = User.objects.filter(is_superuser=True).first() or instance.initiated_by

    action = WorkflowAction.objects.create(
        instance=instance,
        step_number=instance.current_step,
        actor=system_user,
        action='delegate',
        note=f"SLA Breached. Escalated to role: {step.escalation_role}."
    )

    instance.current_status = 'escalated'
    instance.save()

    notify_escalation(instance, step.escalation_role)
    return action

def notify_escalation(instance, escalation_role):
    """
    Dispatches a notification to all active users with the escalation role.
    """
    from django.contrib.auth import get_user_model
    User = get_user_model()
    target_users = User.objects.filter(role=escalation_role, is_active=True)
    if target_users.exists():
        metadata = {
            'title': f"Escalation: SLA Breached",
            'message': f"Workflow instance #{instance.id} has breached SLA.",
            'notif_type': 'task_delayed'
        }
        log_activity(
            actor=instance.initiated_by,
            verb='task_delayed',
            target=instance,
            metadata=metadata,
            notify_users=list(target_users),
            email_also=True
        )

def get_timeline(instance):
    """
    Returns ordered queryset of WorkflowActions for backwards compatibility.
    """
    from apps.workflow.models import WorkflowAction
    return WorkflowAction.objects.filter(instance=instance).order_by('timestamp')

def get_workflow_history(target_object):
    """
    Returns a read-only sequence of history events (WorkflowActions)
    for a given target business object (e.g. LeaveRequest).
    """
    from apps.workflow.models import WorkflowInstance, WorkflowAction
    
    model_name = target_object._meta.model_name
    object_type = 'leave_request' if model_name == 'leaverequest' else model_name
    object_id = str(target_object.id)
    
    instance = WorkflowInstance.objects.filter(object_type=object_type, object_id=object_id).first()
    if not instance:
        return []
        
    return list(WorkflowAction.objects.filter(instance=instance).order_by('timestamp'))

def _workflow_object_type(target_object):
    model_name = target_object._meta.model_name
    return 'leave_request' if model_name == 'leaverequest' else model_name


def prefetch_workflow_timelines(objects):
    """Load the workflow of every object on a page with a fixed number of queries."""
    from apps.workflow.models import WorkflowInstance

    objects = list(objects)
    if not objects:
        return objects
    instances = {}
    queryset = (
        WorkflowInstance.objects
        .filter(object_type=_workflow_object_type(objects[0]), object_id__in=[str(obj.pk) for obj in objects])
        .select_related('definition')
        .prefetch_related('definition__steps', 'actions__actor', 'actions__delegated_by')
        .order_by('-initiated_at')  # newest first, as WorkflowInstance.Meta orders .first()
    )
    for instance in queryset:
        instances.setdefault(instance.object_id, instance)
    for obj in objects:
        obj._prefetched_timeline_instance = instances.get(str(obj.pk))
    return objects


def get_workflow_timeline(target_object):
    """
    Returns a structured, display-ready list of timeline steps and their statuses.
    Each step dictionary contains:
        - step_number: int
        - name: str
        - status: 'completed' | 'current' | 'pending' | 'skipped'
        - approver_role: str
        - actions: list of dicts detailing actions matching this step
    """
    from apps.workflow.models import WorkflowInstance, WorkflowAction
    
    prefetched = getattr(target_object, '_prefetched_timeline_instance', False)
    if prefetched is not False:
        instance = prefetched
    else:
        instance = WorkflowInstance.objects.filter(
            object_type=_workflow_object_type(target_object), object_id=str(target_object.id)
        ).first()
    if not instance:
        return []

    steps = sorted(instance.definition.steps.all(), key=lambda step: step.step_number)
    if prefetched is not False:
        actions = sorted(instance.actions.all(), key=lambda action: action.timestamp)
    else:
        actions = list(
            WorkflowAction.objects.filter(instance=instance)
            .select_related('actor', 'delegated_by').order_by('timestamp')
        )
    
    timeline = []
    
    for step in steps:
        step_actions = [
            {
                'actor': action.actor.email or action.actor.phone,
                'action_taken': action.action,
                'note': action.note,
                'timestamp': action.timestamp,
                'delegated_by': action.delegated_by.email if action.delegated_by else None
            }
            for action in actions if action.step_number == step.step_number
        ]
        
        # Determine status
        status = 'pending'
        if instance.completed_at:
            if instance.current_status == 'rejected':
                has_reject = any(a['action_taken'] == 'reject' for a in step_actions)
                has_any_action = len(step_actions) > 0
                if has_reject:
                    status = 'completed'
                elif step.step_number < instance.current_step or (step.step_number == instance.current_step and has_any_action):
                    status = 'completed'
                else:
                    status = 'skipped'
            elif instance.current_status == 'cancelled':
                has_cancel = any(a['action_taken'] == 'cancel' for a in step_actions)
                if has_cancel or step.step_number == instance.current_step:
                    status = 'cancelled'
                elif step.step_number < instance.current_step:
                    status = 'completed'
                else:
                    status = 'skipped'
            elif instance.current_status == 'approved':
                status = 'completed'
            else:
                status = 'completed'
        else:
            if step.step_number < instance.current_step:
                status = 'completed'
            elif step.step_number == instance.current_step:
                status = 'current'
            else:
                status = 'pending'
                
        timeline.append({
            'step_number': step.step_number,
            'name': step.name,
            'status': status,
            'approver_role': step.approver_role,
            'actions': step_actions
        })
        
    return timeline

