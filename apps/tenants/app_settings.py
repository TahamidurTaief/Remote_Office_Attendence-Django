"""Every company-wide setting that is edited in Settings.

Read a value with ``get_setting('crm.sla_minutes')``. A field exists here only if some code reads it;
``tests_settings.py`` fails for a field nobody uses.
"""
import ipaddress
import json
from dataclasses import dataclass, field

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction

from apps.audit.context import request_memo

CACHE_SECONDS = 300
SECRET_MASK = '\u2022' * 8


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str  # text, textarea, int, bool, choice, multi, email, time, secret, networks
    default: object = ''
    help: str = ''
    choices: tuple = ()
    min: int | None = None
    max: int | None = None
    suffix: str = ''

    def clean(self, raw):
        """Submitted text -> stored value. Raises ValidationError with a message a person can act on."""
        if self.kind == 'bool':
            return raw in (True, 'on', 'true', '1', 1)
        if self.kind == 'multi':
            allowed = {str(value) for value, _ in self.choices}
            values = [str(item) for item in (raw if isinstance(raw, (list, tuple)) else [raw]) if item not in ('', None)]
            if set(values) - allowed:
                raise ValidationError(f'{self.label}: choose from the list.')
            return values
        text = str(raw if raw is not None else '').strip()
        if self.kind == 'int':
            try:
                number = int(text)
            except ValueError:
                raise ValidationError(f'{self.label} must be a whole number.')
            if self.min is not None and number < self.min or self.max is not None and number > self.max:
                raise ValidationError(f'{self.label} must be between {self.min} and {self.max}.')
            return number
        if self.kind == 'choice' and text not in {str(value) for value, _ in self.choices}:
            raise ValidationError(f'{self.label}: choose from the list.')
        if self.kind == 'email' and text:
            try:
                validate_email(text)
            except ValidationError:
                raise ValidationError(f'{self.label} is not a valid email address.')
        if self.kind == 'time':
            hours, _, minutes = text.partition(':')
            if not (hours.isdigit() and minutes.isdigit() and int(hours) < 24 and int(minutes) < 60):
                raise ValidationError(f'{self.label} must be a time such as 09:00.')
            return f'{int(hours):02d}:{int(minutes):02d}'
        if self.kind == 'networks':
            for line in text.split():
                try:
                    ipaddress.ip_network(line, strict=False)
                except ValueError:
                    raise ValidationError(f'{self.label}: "{line}" is not an IP address or network.')
            return '\n'.join(text.split())
        if len(text) > (self.max or (4000 if self.kind == 'textarea' else 255)):
            raise ValidationError(f'{self.label} is too long.')
        return text


@dataclass(frozen=True)
class Card:
    title: str
    description: str
    fields: tuple


@dataclass(frozen=True)
class Section:
    key: str
    title: str
    description: str
    cards: tuple
    view_permission: str = 'settings.view'
    edit_permission: str = 'settings.edit'
    fields: dict = field(init=False, compare=False, default_factory=dict)

    def __post_init__(self):
        self.fields.update({item.key: item for card in self.cards for item in card.fields})


WEEKDAYS = (('5', 'Saturday'), ('6', 'Sunday'), ('0', 'Monday'), ('1', 'Tuesday'), ('2', 'Wednesday'),
            ('3', 'Thursday'), ('4', 'Friday'))

SECTIONS = {section.key: section for section in (
    Section('security', 'Sign-in & passwords', 'Rules for everyone who signs in.', (
        Card('Passwords', 'Checked when a password is set or changed. Existing passwords keep working.', (
            Field('password_min_length', 'Minimum length', 'int', 8, min=8, max=64, suffix='characters'),
            Field('password_require_mixed', 'Require letters and digits', 'bool', False),
        )),
        Card('Failed sign-ins', 'Each further failure after a lock doubles the waiting time, up to 10 minutes.', (
            Field('login_captcha_after', 'Ask for a captcha after', 'int', 3, min=1, max=10, suffix='failures'),
            Field('login_lock_after', 'Lock the account after', 'int', 5, min=3, max=20, suffix='failures'),
        )),
        Card('Sessions', 'The idle timeout is set per role under Role security.', (
            Field('session_max_days', 'Sign everyone out after', 'int', 30, min=1, max=90, suffix='days',
                  help='Counted from sign-in, however active the person is.'),
        )),
        Card('Office network', 'Leave empty to allow the admin area from anywhere. Staff pages are never blocked.', (
            Field('admin_networks', 'Allowed networks for the admin area', 'networks',
                  help='One IP address or network per line, for example 203.0.113.0/24.'),
        )),
    ), 'accounts.view', 'accounts.edit'),
    Section('notifications', 'Email & notifications', 'How the system sends email and reminders.', (
        Card('Outgoing email', 'Leave the server empty to use the one configured on the host.', (
            Field('smtp_host', 'SMTP server', 'text', help='For example smtp.gmail.com'),
            Field('smtp_port', 'Port', 'int', 587, min=1, max=65535),
            Field('smtp_security', 'Encryption', 'choice', 'tls',
                  choices=(('tls', 'STARTTLS (587)'), ('ssl', 'SSL (465)'), ('none', 'None'))),
            Field('smtp_username', 'User name', 'text'),
            Field('smtp_password', 'Password', 'secret'),
            Field('from_email', 'Sender address', 'email', help='Shown as the sender of quotations and reminders.'),
        )),
        Card('CRM reminders', 'In-app and push. Each person can mute them in their own preferences.', (
            Field('crm_digest', 'Morning summary of due follow-ups', 'bool', True),
            Field('crm_digest_time', 'Send the summary at', 'time', '09:00'),
            Field('crm_followup_minutes', 'Remind before a follow-up', 'int', 15, min=5, max=120, suffix='minutes'),
        )),
    )),
    Section('crm', 'CRM rules', 'Assignment, response times, quotations and service contracts.', (
        Card('New leads', 'What happens when an enquiry arrives.', (
            Field('auto_assign', 'Assign new leads automatically', 'bool', True,
                  help='Round robin among the sales people of the business unit who are not on leave or absent.'),
            Field('sla_minutes', 'First response within', 'int', 30, min=5, max=2880, suffix='working minutes'),
            Field('work_start', 'Working day starts', 'time', '09:00'),
            Field('work_end', 'Working day ends', 'time', '18:00'),
            Field('work_days', 'Working days', 'multi', ['5', '6', '0', '1', '2', '3'], choices=WEEKDAYS),
            Field('duplicate_days', 'Merge repeat enquiries within', 'int', 90, min=1, max=365, suffix='days',
                  help='Same phone or email on an open lead adds "Repeat enquiry" to it instead of a second lead.'),
        )),
        Card('Follow-up', 'When the system asks for attention.', (
            Field('stale_days', 'Lead is stale after', 'int', 7, min=1, max=90, suffix='days without activity'),
            Field('no_answer_limit', 'Suggest closing after', 'int', 3, min=2, max=10, suffix='unanswered calls'),
            Field('no_answer_days', 'Try an unanswered call again after', 'int', 2, min=1, max=14, suffix='days'),
        )),
        Card('Quotations', 'Applied when a quotation is created or submitted.', (
            Field('discount_limit', 'Discount allowed without approval', 'int', 10, min=0, max=100, suffix='%'),
            Field('quote_valid_days', 'Quotations are valid for', 'int', 15, min=1, max=180, suffix='days'),
            Field('default_tax', 'Default VAT', 'int', 0, min=0, max=30, suffix='%'),
        )),
        Card('Service & privacy', '', (
            Field('ticket_sla_hours', 'Resolve service tickets within', 'int', 48, min=1, max=720, suffix='hours'),
            Field('ai_mask_contacts', 'Hide customer phone numbers and emails from the AI assistant', 'bool', True),
        )),
    ), 'crm_crm_settings.view', 'crm_crm_settings.edit'),
)}


def _cache_key(tenant_id, section):
    return f'tenant-setting:v1:{tenant_id}:{section}'


def _tenant(tenant):
    from .context import get_current_tenant
    return tenant or get_current_tenant()


def _forget(key):
    request_memo().pop(key, None)
    cache.delete(key)


def section_values(section_key, tenant=None):
    """Stored values over the defaults. Secrets are only marked as present or absent."""
    from .models import TenantSetting
    section, tenant = SECTIONS[section_key], _tenant(tenant)
    stored = None
    if tenant is not None:
        key, memo = _cache_key(tenant.pk, section_key), request_memo()
        stored = memo.get(key)
        if stored is None:
            stored = cache.get(key)
        if stored is None:
            row = TenantSetting.objects.filter(tenant=tenant, section=section_key).first()
            stored = dict(row.values) if row else {}
            stored['_secrets'] = sorted(json.loads(row.secrets)) if row and row.secrets else []
            cache.set(key, stored, CACHE_SECONDS)
        memo[key] = stored
    stored = stored or {}
    values = {}
    for item in section.fields.values():
        if item.kind == 'secret':
            values[item.key] = SECRET_MASK if item.key in stored.get('_secrets', ()) else ''
        else:
            values[item.key] = stored.get(item.key, item.default)
    return values


def get_setting(path, tenant=None):
    section_key, _, key = path.partition('.')
    item = SECTIONS[section_key].fields[key]
    if item.kind != 'secret':
        return section_values(section_key, tenant)[key]
    from .models import TenantSetting  # secrets never enter the cache
    row = TenantSetting.objects.filter(tenant=_tenant(tenant), section=section_key).first()
    return json.loads(row.secrets).get(key, '') if row and row.secrets else ''


def clean_section(section_key, data):
    """``data`` maps field keys to submitted values. Returns cleaned values or raises with one error per field."""
    cleaned, errors = {}, {}
    for item in SECTIONS[section_key].fields.values():
        if item.key not in data:
            continue
        try:
            cleaned[item.key] = item.clean(data[item.key])
        except ValidationError as error:
            errors[item.key] = error.messages
    if section_key == 'crm' and not errors:
        merged = {**section_values('crm'), **cleaned}
        if merged['work_end'] <= merged['work_start']:
            errors['work_end'] = ['The working day must end after it starts.']
        if not merged['work_days']:
            errors['work_days'] = ['Choose at least one working day.']
    if section_key == 'security' and not errors:
        merged = {**section_values('security'), **cleaned}
        if merged['login_lock_after'] < merged['login_captcha_after']:
            errors['login_lock_after'] = ['The lock must not come before the captcha.']
    if errors:
        raise ValidationError(errors)
    return cleaned


def save_section(section_key, data, *, user=None, tenant=None):
    """Validates, stores and audits. Returns the labels that changed. A masked or empty secret is kept."""
    from apps.audit.services import AuditService

    from .models import TenantSetting
    section, tenant = SECTIONS[section_key], _tenant(tenant)
    cleaned = clean_section(section_key, data)
    with transaction.atomic():
        row, _ = TenantSetting.objects.select_for_update().get_or_create(tenant=tenant, section=section_key)
        secrets = json.loads(row.secrets) if row.secrets else {}
        before, after = {}, {}
        for key, value in cleaned.items():
            item = section.fields[key]
            if item.kind == 'secret':
                if value and value != SECRET_MASK and value != secrets.get(key):
                    before[key], after[key] = (SECRET_MASK if key in secrets else ''), 'changed'
                    secrets[key] = value
                continue
            old = row.values.get(key, item.default)
            if old != value:
                before[key], after[key] = old, value
                row.values[key] = value
        if not after:
            return []
        row.secrets = json.dumps(secrets) if secrets else ''
        row.updated_by = user
        row.save()
        AuditService.log_event(
            action='updated', instance=row, actor=user, before=before, after=after, module='settings',
            object_label=section.title, reason=f'Settings changed: {section.title}')
    _forget(_cache_key(tenant.pk, section_key))
    return [section.fields[key].label for key in after]


def clear_secret(section_key, key, *, user=None, tenant=None):
    from apps.audit.services import AuditService

    from .models import TenantSetting
    tenant = _tenant(tenant)
    row = TenantSetting.objects.filter(tenant=tenant, section=section_key).first()
    secrets = json.loads(row.secrets) if row and row.secrets else {}
    if secrets.pop(key, None) is None:
        return
    row.secrets = json.dumps(secrets) if secrets else ''
    row.save(update_fields=['secrets', 'updated_at'])
    AuditService.log_event(action='updated', instance=row, actor=user, before={key: SECRET_MASK}, after={key: 'removed'},
                           module='settings', object_label=SECTIONS[section_key].title)
    _forget(_cache_key(tenant.pk, section_key))


def company_profile(tenant=None):
    """The company profile as a small cached dict; also decides how dates and money look."""
    from .models import CompanyConfiguration
    tenant = _tenant(tenant)
    if tenant is None:
        return dict(COMPANY_DEFAULTS)
    key, memo = f'company-profile:v1:{tenant.pk}', request_memo()  # every date and amount of a page asks for it
    data = memo.get(key)
    if data is None:
        data = cache.get(key)
    if data is None:
        config = CompanyConfiguration.objects.filter(tenant=tenant).first()
        data = dict(COMPANY_DEFAULTS, name=tenant.name)
        if config:
            for name in ('legal_name', 'phone', 'address', 'website', 'tin', 'bin', 'digit_grouping', 'week_start',
                         'date_format', 'time_format', 'currency'):
                data[name] = getattr(config, name) or data[name]
            data['week_start'] = config.week_start
            data['name'] = config.company_name or tenant.name
            data['email'] = config.contact_email
            data['logo'] = config.logo.name if config.logo else ''
        cache.set(key, data, CACHE_SECONDS)
    memo[key] = data
    return data


def forget_company_profile(tenant_id):
    _forget(f'company-profile:v1:{tenant_id}')


COMPANY_DEFAULTS = {
    'name': 'FieldTrack', 'legal_name': '', 'phone': '', 'email': '', 'address': '', 'website': '', 'tin': '', 'bin': '',
    'logo': '', 'currency': 'BDT', 'date_format': 'DD MMM YYYY', 'time_format': '12h', 'digit_grouping': 'indian', 'week_start': 5,
}
DATE_FORMATS = {
    'DD MMM YYYY': 'd M Y', 'DD/MM/YYYY': 'd/m/Y', 'DD-MM-YYYY': 'd-m-Y', 'YYYY-MM-DD': 'Y-m-d', 'MMM D, YYYY': 'M j, Y',
}
TIME_FORMATS = {'12h': 'g:i A', '24h': 'H:i'}
