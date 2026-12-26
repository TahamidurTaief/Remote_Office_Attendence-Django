"""Choices are limited to what the author may address, so a forged id is just invalid."""
from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from apps.branches.models import Branch
from apps.employees.models import Department, EmployeeProfile
from fieldtrack.uploads import check_upload

from . import access
from .models import Announcement

LOCAL = '%Y-%m-%dT%H:%M'
AUDIENCE_FIELDS = {Announcement.BRANCHES: 'branches', Announcement.DEPARTMENTS: 'departments', Announcement.PEOPLE: 'people'}


class PersonField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, person):
        return f'{person.full_name} ({person.employee_id})'


class AnnouncementForm(forms.ModelForm):
    branches = forms.ModelMultipleChoiceField(Branch.objects.none(), required=False, widget=forms.CheckboxSelectMultiple)
    departments = forms.ModelMultipleChoiceField(Department.objects.none(), required=False, widget=forms.CheckboxSelectMultiple)
    people = PersonField(EmployeeProfile.objects.none(), required=False)
    remove_attachment = forms.BooleanField(label='Remove the file', required=False)

    class Meta:
        model = Announcement
        fields = ['kind', 'type', 'priority', 'title', 'body', 'attachment', 'effective_from', 'effective_to', 'audience', 'branches', 'departments', 'people',
                  'publish_at', 'expires_at', 'send_email']
        day = {'attrs': {'type': 'date'}, 'format': '%Y-%m-%d'}
        moment = {'attrs': {'type': 'datetime-local'}, 'format': LOCAL}
        widgets = {
            'body': forms.Textarea(attrs={'rows': 8}), 'attachment': forms.FileInput,
            'effective_from': forms.DateInput(**day), 'effective_to': forms.DateInput(**day),
            'publish_at': forms.DateTimeInput(**moment), 'expires_at': forms.DateTimeInput(**moment),
        }
        labels = {'effective_from': 'Applies from', 'effective_to': 'Applies until', 'publish_at': 'Publish on', 'expires_at': 'Take down on',
                  'audience': 'Who gets it', 'attachment': 'File'}
        help_texts = {'publish_at': 'Leave empty to publish it at once.', 'expires_at': 'Leave empty to keep it on the board.',
                      'attachment': 'PDF, picture or Office file, up to 10 MB.', 'send_email': 'People without an email address are listed for you.'}

    def __init__(self, *args, user, tenant, **kwargs):
        super().__init__(*args, **kwargs)
        item = self.instance
        item.tenant = tenant
        if item._state.adding:
            item.author = user
        # What has gone out keeps its audience. Whom an author chose is changed by nobody else.
        self.audience_is_open = not item.is_public and item.author_id == user.pk
        self.fields['priority'].widget.attrs['class'] = ''
        for name in ('publish_at', 'expires_at'):
            self.fields[name].input_formats = [LOCAL, *forms.DateTimeField.input_formats]
        if item.is_public:
            del self.fields['publish_at']
        if not self.audience_is_open:
            for name in ('audience', 'send_email', *AUDIENCE_FIELDS.values()):
                del self.fields[name]
            return
        self.reachable = access.addressable(user, tenant)
        self.company_wide = access.is_company_wide(user, access.ADD)
        if not self.company_wide:
            self.fields['audience'].choices = [(key, 'Everyone I may address' if key == Announcement.EVERYONE else label)
                                               for key, label in Announcement.AUDIENCES]
        people = self.reachable.order_by()
        self.fields['people'].queryset = self.reachable.order_by('full_name')
        self.fields['branches'].queryset = Branch.objects.filter(is_active=True).filter(
            Q(pk__in=people.values('master_employee__branch')) | Q(pk__in=people.filter(master_employee__branch__isnull=True).values('branch'))).order_by('name')
        names = {name.strip().lower() for name in people.filter(master_employee__department__isnull=True).values_list('department', flat=True) if name}
        old = [pk for pk, name in Department.objects.values_list('pk', 'name') if name.strip().lower() in names] if names else []
        self.fields['departments'].queryset = Department.objects.filter(is_active=True).filter(
            Q(pk__in=people.values('master_employee__department')) | Q(pk__in=old)).order_by('name')

    def clean_attachment(self):
        file = self.cleaned_data.get('attachment')
        if 'attachment' in self.changed_data and file:
            check_upload(file)
        return file

    def clean(self):
        data = super().clean()
        if data.get('kind') == Announcement.ANNOUNCEMENT:
            data['type'] = Announcement.GENERAL
        first, last = data.get('effective_from'), data.get('effective_to')
        if first and last and last < first:
            self.add_error('effective_to', 'It must not end before it starts.')
        out, over, now = data.get('publish_at'), data.get('expires_at'), timezone.now()
        if over and 'expires_at' in self.changed_data and over <= max(out or now, now):
            self.add_error('expires_at', 'Choose a time after it is published.')
        if self.audience_is_open and data.get('audience'):
            self.clean_audience_choice(data)
        return data

    def clean_audience_choice(self, data):
        chosen = AUDIENCE_FIELDS.get(data['audience'])
        for name in AUDIENCE_FIELDS.values():
            if name != chosen:
                data[name] = self.fields[name].queryset.none()  # a choice that was hidden again does not count
        if chosen and chosen in self.errors:
            return
        if chosen and not data.get(chosen):
            self.add_error(chosen, {'branches': 'Choose at least one branch.', 'departments': 'Choose at least one department.',
                                    'people': 'Choose at least one person.'}[chosen])
        elif not chosen and not self.company_wide and not self.reachable.exists():
            self.add_error('audience', 'You cannot address anybody yet. An administrator sets this with the data scope of your "Add announcements" permission.')

    def save(self, commit=True):
        item, old = self.instance, self.initial.get('attachment')
        fresh = 'attachment' in self.changed_data and self.cleaned_data.get('attachment')
        if fresh:
            item.attachment_name = fresh.name[-200:]
        elif self.cleaned_data.get('remove_attachment'):
            item.attachment, item.attachment_name = '', ''
        # A longer validity brings an expired one back to the board.
        if item.is_public:
            over = item.expires_at is not None and item.expires_at <= timezone.now()
            item.status = Announcement.EXPIRED if over else Announcement.PUBLISHED
        self.dropped_file = old if old and (fresh or not item.attachment) else None
        return super().save(commit)
