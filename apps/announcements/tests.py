import io
import shutil
import tempfile
from datetime import date, timedelta
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.accounts.engine import PermissionEngine
from apps.accounts.models import Action, DataScope, Module, Permission, UserPermissionOverride
from apps.accounts.nav_badges import get_badges
from apps.accounts.rbac_registry import RBACRegistryService
from apps.backups import exporter, importer
from apps.branches.models import Branch
from apps.employees.models import Department, Employee, EmployeeProfile, EmployeeStatus
from apps.notifications import outbox
from apps.notifications.models import Notification, OutboxMessage
from apps.notifications.web_push import ALLOWED_PUSH_NOTIFICATION_TYPES
from apps.tenants.app_settings import forget_company_profile
from apps.tenants.context import get_default_tenant
from apps.tenants.models import CompanyConfiguration

from . import access, services
from .models import Announcement, Receipt

User = get_user_model()
MEDIA = tempfile.mkdtemp(prefix='announcements-')


def tearDownModule():
    shutil.rmtree(MEDIA, ignore_errors=True)


def give(user, action, scope):
    codename = f'announcements.{action}'
    permission, _ = Permission.objects.get_or_create(codename=codename, defaults={
        'module': Module.objects.get_or_create(code='announcements', defaults={'name': 'Announcements'})[0],
        'action': Action.objects.get_or_create(code=action, defaults={'name': action.title()})[0], 'name': codename})
    UserPermissionOverride.objects.update_or_create(user=user, permission=permission, defaults={'is_granted': True, 'data_scope': scope})
    PermissionEngine.invalidate_user_cache(user)


def at(**ago):
    return timezone.now() - timedelta(**ago)


# Plain static files: with DEBUG off, as in CI, pages would need collectstatic first.
@override_settings(MEDIA_ROOT=MEDIA, STORAGES={**settings.STORAGES, 'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})
class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = get_default_tenant()
        cls.dhaka, cls.ctg = (Branch.objects.create(name=name, latitude=23, longitude=90, radius_meters=200) for name in ('Dhaka', 'Chittagong'))
        cls.sales, cls.works = (Department.objects.create(name=name, is_global=True) for name in ('Sales', 'Works'))
        cls.boss = User.objects.create_superuser(email='boss@example.com', password='x-Unit-7788')
        cls.author = cls.person('author', cls.dhaka, cls.sales)
        cls.anna = cls.person('anna', cls.dhaka, cls.sales)
        cls.bilal = cls.person('bilal', cls.dhaka, cls.works)
        cls.chitra = cls.person('chitra', cls.ctg, cls.sales)
        for user in (cls.author, cls.anna, cls.bilal, cls.chitra):
            give(user, 'view', DataScope.OWN)
        give(cls.author, 'add', DataScope.BRANCH)

    @classmethod
    def person(cls, name, branch, department):
        phone = f'017111100{User.objects.count():02}'
        user = User.objects.create_user(email=f'{name}@example.com', password='x-Unit-7788', role='staff')
        EmployeeProfile.objects.create(user=user, employee_id=f'P-{name}', full_name=name.title(), branch=branch, phone=phone, joined_date=date(2025, 1, 1))
        # The signal has made the employee record from the profile.
        Employee.objects.filter(user=user).update(personal_email=user.email, branch=branch, department=department, status=EmployeeStatus.ACTIVE)
        return user

    def make(self, author=None, publish=True, branches=(), departments=(), people=(), **values):
        item = Announcement.objects.create(**{'tenant': self.tenant, 'author': author or self.author, 'title': 'Office closed', 'body': 'Stay at home', **values})
        item.branches.set(branches)
        item.departments.set(departments)
        item.people.set(EmployeeProfile.objects.filter(user__in=people))
        if publish:
            services.submit(item, 'https://crm.example.com/')
            outbox.drain()
            item.refresh_from_db()
        return item

    def readers(self, item):
        return set(User.objects.filter(announcement_receipts__announcement=item))

    def form(self, **values):
        return {'kind': 'announcement', 'type': 'general', 'priority': 1, 'title': 'Hello', 'body': 'Text', 'audience': 'everyone', 'action': 'publish', **values}

    def get(self, user, name, *args, status=200, **query):
        self.client.force_login(user)
        response = self.client.get(reverse(f'announcements:{name}', args=args), query)
        self.assertEqual(response.status_code, status)
        return response

    def post(self, user, name, *args, status=302, data=None, **extra):
        self.client.force_login(user)
        response = self.client.post(reverse(f'announcements:{name}', args=args), data or {}, **extra)
        self.assertEqual(response.status_code, status, getattr(response, 'context', None) and response.context.get('form') and response.context['form'].errors)
        return response


class AudienceTests(Base):
    def test_everyone_means_the_scope_of_the_author(self):
        self.assertEqual(self.readers(self.make()), {self.anna, self.bilal})

    def test_everyone_of_a_company_wide_author(self):
        self.assertEqual(self.readers(self.make(self.boss)), {self.author, self.anna, self.bilal, self.chitra})

    def test_branches_departments_and_people(self):
        for audience, expected in (({'audience': 'branches', 'branches': [self.ctg]}, {self.chitra}),
                                   ({'audience': 'departments', 'departments': [self.sales]}, {self.author, self.anna, self.chitra}),
                                   ({'audience': 'people', 'people': [self.bilal, self.chitra]}, {self.bilal, self.chitra})):
            with self.subTest(audience['audience']):
                self.assertEqual(self.readers(self.make(self.boss, **audience)), expected)

    def test_the_scope_also_limits_a_choice(self):
        self.assertEqual(self.readers(self.make(audience='departments', departments=[self.sales])), {self.anna})
        self.assertEqual(self.readers(self.make(audience='people', people=[self.anna, self.chitra])), {self.anna})

    def test_a_forged_choice_is_refused(self):
        outsider = EmployeeProfile.objects.get(user=self.chitra).pk
        for data in ({'audience': 'people', 'people': [outsider]}, {'audience': 'branches', 'branches': [self.ctg.pk]}):
            response = self.post(self.author, 'add', data=self.form(**data), status=200)
            self.assertIn(data['audience'], response.context['form'].errors)
        self.assertFalse(Announcement.objects.exists())

    def test_the_form_offers_only_the_scope(self):
        form = self.get(self.author, 'add').context['form']
        self.assertEqual(list(form.fields['branches'].queryset), [self.dhaka])
        self.assertEqual({person.user for person in form.fields['people'].queryset}, {self.anna, self.bilal})

    def test_rights_are_checked_again_when_it_goes_out(self):
        item = self.make(publish=False)
        services.submit(item, '')
        UserPermissionOverride.objects.filter(user=self.author, permission__codename='announcements.add').delete()
        PermissionEngine.invalidate_user_cache(self.author)
        services.run_due()
        item.refresh_from_db()
        self.assertEqual((item.status, item.receipts.count()), (Announcement.DRAFT, 0))
        self.assertTrue(item.problem)

    def test_people_who_left_get_nothing(self):
        User.objects.filter(pk=self.anna.pk).update(is_active=False)
        self.assertEqual(self.readers(self.make()), {self.bilal})

    def test_writing_needs_the_permission(self):
        self.get(self.anna, 'add', status=403)
        self.post(self.anna, 'add', data=self.form(), status=403)

    def test_own_scope_reaches_nobody(self):
        give(self.anna, 'add', DataScope.OWN)
        self.assertIn('audience', self.post(self.anna, 'add', data=self.form(), status=200).context['form'].errors)


class PublishTests(Base):
    def test_one_notification_each_that_staff_can_see(self):
        item = self.make(kind='notice', type='holiday')
        told = Notification.objects.filter(link=item.get_absolute_url())
        self.assertEqual({n.recipient for n in told}, {self.anna, self.bilal})
        self.assertEqual(told.count(), 2)
        self.assertEqual({n.notif_type for n in told}, {'notice'})
        for kind in ('announcement', 'notice'):
            self.assertIn(kind, dict(Notification.NOTIF_TYPES))
            self.assertIn(kind, Notification.PERSONAL_TYPES)
            self.assertIn(kind, ALLOWED_PUSH_NOTIFICATION_TYPES)
        self.client.force_login(self.anna)
        self.assertContains(self.client.get(reverse('notifications:list')), 'New holiday notice')

    def test_publishing_twice_sends_once(self):
        item = self.make(send_email=True)
        counts = lambda: (Receipt.objects.count(), Notification.objects.count(), len(mail.outbox))  # noqa: E731
        before = counts()
        self.assertEqual(before, (2, 2, 2))
        self.assertEqual(services.publish(item.pk), 0)
        outbox.enqueue('announcement', {'announcement': item.pk})
        outbox.drain()
        services.run_due()
        self.post(self.boss, 'edit', item.pk, data=self.form())
        outbox.drain()
        self.assertEqual(counts(), before)

    def test_half_a_publication_leaves_nothing(self):
        item = self.make(publish=False)
        services.submit(item, '')
        with patch('apps.announcements.services.outbox.enqueue_many', side_effect=RuntimeError), self.assertLogs('apps.announcements.services', 'ERROR'):
            services.run_due()
        item.refresh_from_db()
        self.assertEqual((item.status, Receipt.objects.count(), Notification.objects.count()), (Announcement.SCHEDULED, 0, 0))
        services.run_due()
        self.assertEqual(Receipt.objects.count(), 2)

    def test_the_worker_publishes_and_expires_on_time(self):
        self.post(self.author, 'add', data=self.form(publish_at=timezone.localtime(at(days=-1)).strftime('%Y-%m-%dT%H:%M'),
                                                      expires_at=timezone.localtime(at(days=-2)).strftime('%Y-%m-%dT%H:%M')))
        item = Announcement.objects.get()
        call_command('run_worker', '--once', stdout=io.StringIO())
        self.assertEqual(Receipt.objects.count(), 0)
        self.get(self.anna, 'detail', item.pk, status=404)
        Announcement.objects.update(publish_at=at(minutes=1))
        call_command('run_worker', '--once', stdout=io.StringIO())
        self.assertEqual(Receipt.objects.count(), 2)
        self.get(self.anna, 'detail', item.pk)
        Announcement.objects.update(expires_at=at(minutes=1))
        call_command('run_worker', '--once', stdout=io.StringIO())
        item.refresh_from_db()
        self.assertEqual(item.status, Announcement.EXPIRED)
        self.assertFalse(Notification.objects.filter(recipient=self.anna, is_read=False).exists())

    def test_expired_before_it_was_published(self):
        item = self.make(publish=False, status='scheduled', publish_at=at(days=2), expires_at=at(days=1))
        services.run_due()
        item.refresh_from_db()
        self.assertEqual((item.status, item.receipts.count()), (Announcement.DRAFT, 0))

    def test_a_draft_tells_nobody(self):
        self.post(self.author, 'add', data=self.form(action='draft'))
        services.run_due()
        self.assertEqual(outbox.drain(), 0)
        self.assertEqual(Announcement.objects.get().status, Announcement.DRAFT)

    def test_dates_must_make_sense(self):
        past = timezone.localtime(at(days=1)).strftime('%Y-%m-%dT%H:%M')
        errors = self.post(self.author, 'add', status=200, data=self.form(
            expires_at=past, effective_from='2026-05-02', effective_to='2026-05-01')).context['form'].errors
        self.assertEqual(set(errors), {'expires_at', 'effective_to'})


class ReadingTests(Base):
    def test_only_the_audience_sees_it(self):
        item = self.make()
        self.get(self.anna, 'detail', item.pk)
        for name in ('detail', 'attachment', 'edit'):
            self.get(self.chitra, name, item.pk, status=404)
        for name in ('read', 'remind', 'delete'):
            self.post(self.chitra, name, item.pk, status=404)
        self.assertEqual(len(self.get(self.chitra, 'board').context['page_obj']), 0)

    def test_expired_is_hidden_at_once(self):
        item = self.make()
        Announcement.objects.update(expires_at=at(minutes=1))  # and the worker has not been there yet
        self.get(self.anna, 'detail', item.pk, status=404)
        self.post(self.anna, 'read', item.pk, status=404)
        self.assertEqual(len(self.get(self.anna, 'board').context['page_obj']), 0)
        self.assertNotContains(self.get(self.anna, 'unread'), 'Office closed')
        self.assertEqual(services.unread(self.anna, self.tenant).count(), 0)
        self.get(self.author, 'detail', item.pk)  # still there for the author

    def test_looking_is_not_reading(self):
        item = self.make()
        self.get(self.anna, 'detail', item.pk)
        self.assertIsNone(item.receipts.get(user=self.anna).read_at)

    def test_got_it_counts_once_and_clears_menu_and_bell(self):
        item = self.make()
        self.assertEqual(get_badges(self.anna, 'staff')['announcements'], 1)
        with self.captureOnCommitCallbacks(execute=True):
            self.post(self.anna, 'read', item.pk)
        first = item.receipts.get(user=self.anna).read_at
        self.post(self.anna, 'read', item.pk)
        self.assertEqual(item.receipts.get(user=self.anna).read_at, first)
        self.assertEqual(get_badges(self.anna, 'staff').get('announcements', 0), 0)
        self.assertFalse(Notification.objects.filter(recipient=self.anna, is_read=False).exists())
        page = self.get(self.author, 'detail', item.pk)
        self.assertEqual({key: page.context['counts'][key] for key in ('all', 'read', 'unread')}, {'all': 2, 'read': 1, 'unread': 1})
        self.assertContains(page, '1 of 2 people')
        shown = self.get(self.author, 'detail', item.pk, who='unread').context['page_obj']
        self.assertEqual([entry.user for entry in shown], [self.bilal])
        self.assertEqual(self.get(self.author, 'board', tab='mine').context['page_obj'][0].read_count, 1)

    def test_the_dialog_shows_one_after_the_other(self):
        plain, urgent = self.make(title='Plain one'), self.make(title='Urgent one', priority=3)
        dialog = self.get(self.anna, 'unread')
        self.assertContains(dialog, 'Urgent one')
        self.assertContains(dialog, '1 more to read')
        self.assertIn('no-store', dialog['Cache-Control'])
        answer = self.post(self.anna, 'read', urgent.pk, status=200, HTTP_HX_REQUEST='true')
        self.assertContains(answer, 'Plain one')
        self.assertNotIn('HX-Trigger-After-Settle', answer)
        answer = self.post(self.anna, 'read', plain.pk, status=200, HTTP_HX_REQUEST='true')
        self.assertIn('ft:close-modal', answer['HX-Trigger-After-Settle'])
        self.assertIn('"ft:bell": {"unread": 0}', answer['HX-Trigger'])
        self.assertEqual(self.get(self.anna, 'unread').content.strip(), b'')

    def test_the_dashboards_ask_for_the_dialog(self):
        self.make(self.boss)
        with self.captureOnCommitCallbacks(execute=True):
            pass
        self.client.force_login(self.anna)
        home = self.client.get(reverse('staff:home'))
        self.assertContains(home, reverse('announcements:unread'))
        self.assertContains(home, '<span class="font-bold" data-ft-count="announcements">1</span>', html=True)
        self.client.force_login(self.boss)
        self.assertContains(self.client.get(reverse('admin_panel:dashboard'), follow=True), reverse('announcements:unread'))

    def test_the_board_needs_its_permission_but_reading_does_not(self):
        item = self.make()
        UserPermissionOverride.objects.filter(user=self.anna).delete()
        PermissionEngine.invalidate_user_cache(self.anna)
        self.get(self.anna, 'board', status=403)
        self.get(self.anna, 'detail', item.pk)

    def test_filters(self):
        self.make(title='Eid', kind='notice', type='holiday', priority=2)
        self.make(title='Party')
        for query, titles in (({}, {'Eid', 'Party'}), ({'kind': 'notice'}, {'Eid'}), ({'type': 'holiday'}, {'Eid'}), ({'priority': 1}, {'Party'}),
                              ({'q': 'part'}, {'Party'}), ({'state': 'read'}, set()), ({'state': 'unread'}, {'Eid', 'Party'}), ({'type': 'nonsense'}, {'Eid', 'Party'})):
            with self.subTest(query):
                self.assertEqual({item.title for item in self.get(self.anna, 'board', **query).context['page_obj']}, titles)

    def test_text_is_escaped(self):
        item = self.make(title='<script>x</script>', body='<img src=x onerror=1> & more')
        for response in (self.get(self.anna, 'detail', item.pk), self.get(self.anna, 'board'), self.get(self.anna, 'unread')):
            self.assertNotContains(response, '<script>x')
            self.assertNotContains(response, '<img src=x')
            self.assertContains(response, '&lt;script&gt;x')

    def test_the_file_is_only_for_the_audience(self):
        self.post(self.author, 'add', data=self.form(attachment=SimpleUploadedFile('Plan 2026.pdf', b'%PDF-1.4 plan')))
        outbox.drain()
        item = Announcement.objects.get()
        self.assertEqual(item.attachment_name, 'Plan 2026.pdf')
        response = self.get(self.anna, 'attachment', item.pk)
        self.assertIn('attachment', response['Content-Disposition'])
        self.assertEqual(b''.join(response.streaming_content), b'%PDF-1.4 plan')
        self.get(self.chitra, 'attachment', item.pk, status=404)
        self.assertEqual(self.client.get(f'/media/{item.attachment.name}').status_code, 404)

    def test_a_program_is_not_accepted(self):
        response = self.post(self.author, 'add', status=200, data=self.form(attachment=SimpleUploadedFile('a.html', b'<script></script>')))
        self.assertIn('attachment', response.context['form'].errors)


class ManagingTests(Base):
    def test_reminding_only_the_others(self):
        item = self.make(send_email=True)
        services.mark_read(item, self.anna)
        mail.outbox.clear()
        self.post(self.author, 'remind', item.pk)
        outbox.drain()
        self.assertEqual([message.to for message in mail.outbox], [[self.bilal.email]])
        self.assertTrue(mail.outbox[0].subject.startswith('Reminder: '))
        self.assertEqual(Notification.objects.filter(recipient=self.bilal, is_read=False).count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.anna).count(), 1)
        self.post(self.author, 'remind', item.pk)  # at once again
        outbox.drain()
        self.assertEqual(len(mail.outbox), 1)
        Announcement.objects.update(reminded_at=at(hours=2))
        self.post(self.author, 'remind', item.pk)
        outbox.drain()
        self.assertEqual(len(mail.outbox), 2)

    def test_readers_cannot_manage(self):
        item = self.make()
        for name in ('remind', 'delete'):
            self.post(self.anna, name, item.pk, status=403)
        self.get(self.anna, 'edit', item.pk, status=403)
        self.assertNotContains(self.get(self.anna, 'detail', item.pk), 'Who has read it')

    def test_published_work_needs_the_wider_permissions(self):
        item = self.make()
        self.get(self.author, 'edit', item.pk, status=403)
        self.post(self.author, 'delete', item.pk, status=403)
        give(self.author, 'edit', DataScope.BRANCH)
        give(self.author, 'delete', DataScope.BRANCH)
        self.post(self.author, 'edit', item.pk, data=self.form(title='New title', audience='people'))
        item.refresh_from_db()
        self.assertEqual((item.title, item.audience, item.status), ('New title', 'everyone', 'published'))
        self.post(self.author, 'delete', item.pk)
        self.assertFalse(Announcement.objects.exists() or Notification.objects.exists())

    def test_the_scope_of_edit(self):
        give(self.chitra, 'edit', DataScope.BRANCH)
        give(self.bilal, 'edit', DataScope.BRANCH)
        draft = self.make(publish=False)
        self.get(self.chitra, 'detail', draft.pk, status=404)
        self.get(self.bilal, 'edit', draft.pk)
        self.post(self.bilal, 'edit', draft.pk, data=self.form(title='Better', audience='people'))
        draft.refresh_from_db()
        self.assertEqual((draft.title, draft.status, draft.audience), ('Better', 'draft', 'everyone'))  # only the author publishes

    def test_a_later_end_brings_it_back(self):
        item = self.make(expires_at=at(days=-1))
        Announcement.objects.update(expires_at=at(minutes=1))
        services.run_due()
        self.get(self.anna, 'detail', item.pk, status=404)
        self.post(self.boss, 'edit', item.pk, data=self.form(expires_at=timezone.localtime(at(days=-3)).strftime('%Y-%m-%dT%H:%M')))
        self.get(self.anna, 'detail', item.pk)

    def test_the_file_goes_with_it(self):
        item = self.make(publish=False)
        item.attachment.save('a.pdf', ContentFile(b'%PDF-1.4'))
        name = item.attachment.name
        with self.captureOnCommitCallbacks(execute=True):
            self.post(self.author, 'delete', item.pk)
        self.assertFalse(default_storage.exists(name))


class EmailTests(Base):
    def company(self, logo=False):
        config, _ = CompanyConfiguration.objects.get_or_create(tenant=self.tenant)
        config.company_name = 'Sign & Tech <Ltd>'
        if logo:
            picture = io.BytesIO()
            Image.new('RGB', (900, 300), 'red').save(picture, 'PNG')
            config.logo.save('logo.png', ContentFile(picture.getvalue()), save=False)
        config.save()
        forget_company_profile(self.tenant.pk)

    def test_html_and_text_with_name_and_logo(self):
        self.company(logo=True)
        item = self.make(audience='people', people=[self.anna], send_email=True, title='A <b>bold</b> title', body='Line one\n<script>bad()</script> & more')
        message, = mail.outbox
        self.assertEqual((message.to, message.subject), ([self.anna.email], 'A <b>bold</b> title | Sign & Tech <Ltd>'))
        link = f'https://crm.example.com{item.get_absolute_url()}'
        for text in (item.title, item.body, link, 'Sign & Tech <Ltd>'):
            self.assertIn(text, message.body)
        (html, kind), = message.alternatives
        self.assertEqual(kind, 'text/html')
        for text in ('Sign &amp; Tech &lt;Ltd&gt;', 'A &lt;b&gt;bold&lt;/b&gt; title', '&lt;script&gt;bad()&lt;/script&gt; &amp; more', link, 'cid:company-logo', 'width=device-width'):
            self.assertIn(text, html)
        self.assertNotIn('<script', html)
        logo, = message.attachments
        self.assertEqual((logo.get_content_type(), logo['Content-ID']), ('image/png', '<company-logo>'))
        self.assertIn(b'multipart/related', message.message().as_bytes())

    def test_without_a_logo_the_name_stands_there(self):
        self.company()
        self.make(audience='people', people=[self.anna], send_email=True)
        self.assertNotIn('<img', mail.outbox[0].alternatives[0][0])
        self.assertEqual(mail.outbox[0].attachments, [])

    def test_a_line_break_cannot_become_a_header(self):
        self.make(audience='people', people=[self.anna], send_email=True, title='Hello\nBcc: all@example.com')
        self.assertNotIn('Bcc', mail.outbox[0].message())

    def test_people_without_an_address_are_listed(self):
        User.objects.filter(pk=self.bilal.pk).update(email='')
        item = self.make(send_email=True)
        self.assertEqual([message.to for message in mail.outbox], [[self.anna.email]])
        self.assertEqual(self.readers(item), {self.anna, self.bilal})  # but they see it in the application
        page = self.get(self.author, 'detail', item.pk, who='no_email')
        self.assertEqual([entry.user for entry in page.context['page_obj']], [self.bilal])
        self.assertContains(page, '1 person has no email address')

    def test_no_email_unless_wanted(self):
        self.make()
        self.assertEqual(mail.outbox, [])
        self.assertFalse(OutboxMessage.objects.filter(kind='announcement_email').exists())


class BackupTests(Base):
    def test_it_comes_back_with_audience_readers_and_file(self):
        item = self.make(self.boss, audience='branches', branches=[self.dhaka], attachment=ContentFile(b'%PDF-1.4', 'a.pdf'))
        services.mark_read(item, self.anna)
        for label in importer.UNSUPPORTED_IDENTITY_MODELS:  # the importer refuses archives with these, whatever the module
            apps.get_model(label).objects.all().delete()
        with tempfile.TemporaryDirectory() as folder:
            path = f'{folder}/all.zip'
            exporter.export_portable_archive(path)
            item.attachment.delete(save=False)
            Announcement.objects.all().delete()
            importer.execute_additive_import(path, expected_sha256=importer.compute_file_sha256(path))
        back = Announcement.objects.get()
        self.assertEqual((back.uid, back.title, back.status, back.author, list(back.branches.all())), (item.uid, item.title, 'published', self.boss, [self.dhaka]))
        self.assertEqual(self.readers(back), {self.author, self.anna, self.bilal})
        self.assertIsNotNone(back.receipts.get(user=self.anna).read_at)
        self.assertTrue(default_storage.exists(back.attachment.name))


class RightsTests(TestCase):
    def test_every_role_can_open_the_board_and_only_admins_write(self):
        from apps.accounts.models import Role, RolePermission
        own = Role.objects.create(name='Drivers', code='drivers')
        RBACRegistryService.sync_database()
        call_command('bootstrap_rbac', stdout=io.StringIO())
        rows = RolePermission.objects.filter(permission__codename__startswith='announcements.').values_list('role__code', 'permission__codename')
        self.assertIn((own.code, 'announcements.view'), rows)
        self.assertIn(('staff', 'announcements.view'), rows)
        self.assertNotIn(('staff', 'announcements.add'), rows)
        self.assertIn(('admin', 'announcements.add'), rows)
        RolePermission.objects.filter(role=own).delete()
        call_command('bootstrap_rbac', stdout=io.StringIO())
        self.assertFalse(RolePermission.objects.filter(role=own).exists())  # taking it away lasts
