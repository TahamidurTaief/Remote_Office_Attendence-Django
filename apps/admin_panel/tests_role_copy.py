from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Permission, Role, RolePermission, UserPermissionOverride, UserRoleAssignment

User = get_user_model()


class RoleCopyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)
        cls.owner = User.objects.create_superuser(email='owner@example.test', password='x-Pass-12345')
        cls.source = Role.objects.create(name='Source', code='source_role')
        for code, scope in (('employees.view', 'branch'), ('crm.view', 'team')):
            RolePermission.objects.create(role=cls.source, permission=Permission.objects.get(codename=code), data_scope=scope)

    def setUp(self):
        cache.clear()

    def sign_in(self, user):
        self.client.force_login(user)

    def copy(self, source, name='New team'):
        return self.client.post(reverse('admin_panel:role_create'),
                                {'copy': source.pk, 'name': name, 'code': '', 'description': '', 'is_active': 'true'})

    def test_copy_takes_permissions_and_scopes(self):
        self.sign_in(self.owner)
        page = self.client.get(reverse('admin_panel:role_create') + f'?copy={self.source.pk}')
        self.assertContains(page, 'Source copy')
        response = self.copy(self.source)
        role = Role.objects.get(name='New team')
        self.assertRedirects(response, reverse('admin_panel:role_matrix', args=[role.pk]), fetch_redirect_response=False)
        self.assertEqual(dict(role.role_permissions.values_list('permission__codename', 'data_scope')),
                         {'employees.view': 'branch', 'crm.view': 'team'})

    def test_nobody_can_copy_more_than_they_hold(self):
        clerk = User.objects.create_user(email='clerk@example.test', password='x-Pass-12345', role='admin')
        UserRoleAssignment.objects.filter(user=clerk).delete()
        small = Role.objects.create(name='Role editor', code='role_editor')
        for code in ('accounts.view', 'accounts.edit'):
            RolePermission.objects.create(role=small, permission=Permission.objects.get(codename=code), data_scope='global')
        UserRoleAssignment.objects.create(user=clerk, role=small)
        self.sign_in(clerk)
        response = self.copy(self.source)
        self.assertContains(response, 'do not hold this permission')
        self.assertFalse(Role.objects.filter(name='New team').exists())

    def test_protected_role_cannot_be_copied(self):
        self.sign_in(self.owner)
        owner_role = Role.objects.get(code='system_owner')
        self.assertEqual(self.copy(owner_role).status_code, 403)

    def test_effective_permissions_show_the_final_answer(self):
        person = User.objects.create_user(email='p@example.test', password='x-Pass-12345', role='staff')
        UserRoleAssignment.objects.filter(user=person).delete()
        UserRoleAssignment.objects.create(user=person, role=self.source)
        UserPermissionOverride.objects.create(user=person, permission=Permission.objects.get(codename='crm.view'), is_granted=False)
        self.sign_in(self.owner)
        effective = self.client.get(reverse('admin_panel:user_permissions', args=[person.pk])).context['effective']
        self.assertEqual(len(effective['modules']), 1)
        self.assertEqual(effective['refused'], [("Permission 'crm.view' is explicitly revoked.", 1)])
