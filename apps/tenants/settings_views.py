"""Settings pages. Fields and rules live in app_settings.py; these views only render and save them."""
from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from apps.accounts.decorators import require_reauth
from apps.accounts.engine import PermissionEngine
from apps.accounts.models import UserPreference
from apps.audit.services import AuditService

from .app_settings import DATE_FORMATS, SECTIONS, company_profile, forget_company_profile, get_setting, save_section, section_values
from .models import CompanyConfiguration, JobRun
from .services import CompanyConfigurationService


def may(user, codename):
    return user.is_superuser or PermissionEngine.evaluate(user, codename).allowed


class SettingsView(LoginRequiredMixin, View):
    """GET needs ``view_permission``, anything else ``edit_permission``."""
    view_permission = 'settings.view'
    edit_permission = 'settings.edit'
    sensitive = False  # True: asks for the password again before the page opens

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            needed = self.view_permission if request.method in ('GET', 'HEAD', 'OPTIONS') else self.edit_permission
            if not may(request.user, needed):
                raise PermissionDenied('You do not have access to these settings.')
            self.tenant = CompanyConfigurationService.get_canonical_tenant(request)
            if self.tenant is None:
                raise PermissionDenied('No active company for this account.')
            self.can_edit = may(request.user, self.edit_permission)
        handler = super().dispatch
        return (require_reauth(handler) if self.sensitive else handler)(request, *args, **kwargs)


class CompanyProfileForm(forms.ModelForm):
    MAX_LOGO_BYTES = 1024 * 1024

    class Meta:
        model = CompanyConfiguration
        fields = ['company_name', 'legal_name', 'phone', 'contact_email', 'website', 'address', 'tin', 'bin', 'logo',
                  'date_format', 'time_format', 'currency', 'digit_grouping', 'week_start']
        widgets = {'address': forms.Textarea(attrs={'rows': 3})}

    date_format = forms.ChoiceField(choices=[(key, key) for key in DATE_FORMATS])
    time_format = forms.ChoiceField(choices=[('12h', '2:30 PM'), ('24h', '14:30')])
    currency = forms.ChoiceField(choices=[('BDT', '\u09f3 Taka (BDT)'), ('USD', '$ US dollar'), ('EUR', '\u20ac Euro')])

    def clean_logo(self):
        logo = self.cleaned_data.get('logo')
        if logo and hasattr(logo, 'image'):  # newly uploaded
            if logo.size > self.MAX_LOGO_BYTES:
                raise ValidationError('Use a logo smaller than 1 MB.')
            if logo.image.format not in ('PNG', 'JPEG', 'WEBP'):
                raise ValidationError('Use a PNG, JPEG or WebP image.')
        return logo


class CompanyProfileView(SettingsView):
    def config(self):
        return CompanyConfiguration.objects.get_or_create(tenant=self.tenant, defaults={'company_name': self.tenant.name})[0]

    def render(self, form, status=200):
        return render(self.request, 'settings/company.html', {'form': form, 'can_edit': self.can_edit}, status=status)

    def get(self, request):
        return self.render(CompanyProfileForm(instance=self.config()))

    def post(self, request):
        config = self.config()
        before = {name: str(getattr(config, name) or '') for name in CompanyProfileForm.Meta.fields}
        form = CompanyProfileForm(request.POST, request.FILES, instance=config)
        if not form.is_valid():
            return self.render(form, status=422)
        if form.has_changed():
            form.save()
            forget_company_profile(self.tenant.pk)
            AuditService.log_event(
                action='updated', instance=config, actor=request.user, module='settings', object_label='Company profile',
                before={name: before[name] for name in form.changed_data},
                after={name: str(getattr(config, name) or '') for name in form.changed_data}, request=request)
        messages.success(request, 'Company profile saved.')
        return redirect('settings:company')


class JobsView(SettingsView):
    """What the scheduler did. The commands and their times are in docs/scheduling.md."""
    JOBS = {
        'crm_assign_unassigned': 'Give new leads an owner', 'crm_sla_check': 'Warn about late first calls',
        'crm_followup_digest': 'Follow-up reminders', 'crm_expire_quotations': 'Close quotations past their date',
        'crm_amc_renewals': 'AMC renewals and visits', 'crm_stale_leads': 'Find leads nobody works on',
        'run_daily_attendance_jobs': 'Close yesterday\u2019s attendance', 'generate_ot_candidates': 'Overtime requests',
        'send_missing_checkout_reminders': 'Forgotten check-outs', 'dispatch_event_reminders': 'Calendar reminders',
        'check_expiring_documents': 'Documents that expire', 'reactivate_suspended': 'End of suspensions',
        'check_workflow_sla': 'Late approvals', 'run_backup': 'Backup',
    }

    def get(self, request):
        jobs = []
        for name, label in self.JOBS.items():
            runs = list(JobRun.objects.filter(tenant=self.tenant, name=name)[:5])
            for run in runs:
                run.summary = ', '.join(f"{key.replace('_', ' ')}: {value}" for key, value in run.counts.items()) or 'Done'
            jobs.append({'name': name, 'label': label, 'runs': runs})
        from apps.notifications import outbox
        return render(request, 'settings/jobs.html', {'jobs': jobs, 'worker': outbox.state()})


class SectionView(SettingsView):
    section_key = ''

    @property
    def sensitive(self):
        return self.section_key == 'security'

    @property
    def section(self):
        return SECTIONS[self.section_key]

    @property
    def view_permission(self):
        return self.section.view_permission

    @property
    def edit_permission(self):
        return self.section.edit_permission

    def render(self, values, errors=None, status=200):
        errors = errors or {}
        cards = [{
            'title': card.title, 'description': card.description,
            'fields': [{'field': item, 'value': values.get(item.key), 'error': ' '.join(errors.get(item.key, []))}
                       for item in card.fields],
        } for card in self.section.cards]
        return render(self.request, 'settings/section.html', {
            'section': self.section, 'cards': cards, 'errors': errors, 'can_edit': self.can_edit,
        }, status=status)

    def get(self, request):
        return self.render(section_values(self.section_key, self.tenant))

    def post(self, request):
        data = {}
        for item in self.section.fields.values():
            data[item.key] = request.POST.getlist(item.key) if item.kind == 'multi' else request.POST.get(item.key, '')
        if self.section_key == 'security' and data['admin_networks'].strip() and not self.keeps_me_in(data['admin_networks']):
            return self.render(data, {'admin_networks': [
                'Your own address is not in this list, so saving would lock you out. Add it first.']}, status=422)
        try:
            changed = save_section(self.section_key, data, user=request.user, tenant=self.tenant)
        except ValidationError as error:
            return self.render(data, error.message_dict, status=422)
        messages.success(request, f'Saved: {", ".join(changed)}.' if changed else 'Nothing changed.')
        return redirect(request.path)

    def keeps_me_in(self, networks):
        from apps.accounts.middleware import SignInRulesMiddleware
        try:
            return SignInRulesMiddleware.is_allowed(self.request, networks)
        except ValueError:
            return True  # malformed lines get their own message


class TestEmailView(SettingsView):
    def post(self, request):
        from django.core.mail import EmailMessage
        if not request.user.email:
            messages.error(request, 'Your own account has no email address to send a test to.')
            return redirect('settings:notifications')
        try:
            EmailMessage(
                subject=f"Test email from {company_profile(self.tenant)['name']}",
                body='Email sending works. Quotations and reminders will use this server.', to=[request.user.email],
            ).send()
        except Exception as error:  # any mail server problem belongs on the page, not in a 500
            messages.error(request, f'The mail server did not accept the test: {type(error).__name__}. '
                                    'Check the server, port, encryption, user name and password.')
        else:
            messages.success(request, f'Test email sent to {request.user.email}.')
        return redirect('settings:notifications')


class PersonalPreferencesView(LoginRequiredMixin, View):
    def get(self, request):
        preference = UserPreference.objects.filter(user=request.user).first()
        muted = set(preference.muted_notifications if preference else [])
        return render(request, 'settings/personal.html', {
            'groups': [(key, label, key not in muted) for key, label in UserPreference.NOTIFICATION_GROUPS],
        })

    def post(self, request):
        wanted = set(request.POST.getlist('notify'))
        muted = [key for key, _ in UserPreference.NOTIFICATION_GROUPS if key not in wanted]
        UserPreference.objects.update_or_create(user=request.user, defaults={'muted_notifications': muted})
        messages.success(request, 'Your preferences are saved.')
        return redirect('settings:personal')


class SettingsHomeView(SettingsView):
    def get(self, request):
        return render(request, 'settings/home.html', {'checks': health_checks(self.tenant)})


def health_checks(tenant):
    """What an administrator should look at. Each entry: state (good, warn, bad), title, detail, link."""
    from apps.accounts.models import CustomUser, SecurityPolicy
    from apps.backups.models import BackupRecord

    now, checks = timezone.now(), []

    def add(state, title, detail, url_name=''):
        checks.append({'state': state, 'title': title, 'detail': detail, 'url': reverse(url_name) if url_name else ''})

    profile = company_profile(tenant)
    missing = [label for key, label in (('address', 'address'), ('phone', 'phone'), ('logo', 'logo')) if not profile.get(key)]
    add('warn' if missing else 'good', 'Company profile',
        f"Quotations print without your {', '.join(missing)}." if missing else 'Complete.', 'settings:company')

    has_server = bool(get_setting('notifications.smtp_host', tenant) or settings.EMAIL_HOST_USER)
    add('good' if has_server else 'warn', 'Outgoing email',
        'A mail server is set.' if has_server else 'No mail server is set, so quotations cannot be emailed.', 'settings:notifications')

    last = BackupRecord.objects.filter(status='completed').order_by('-pk').first()
    age = (now - last.created_at).days if last else None
    add('bad' if last is None else 'warn' if age > 3 else 'good', 'Backups',
        'No backup has been made yet.' if last is None else 'Last backup today.' if age == 0 else f'Last backup {age} days ago.',
        'backups:backup_list')

    unprotected = CustomUser.objects.filter(is_superuser=True, is_active=True).exclude(security_profile__mfa_enabled=True).count()
    mfa = SecurityPolicy.objects.filter(role='admin', mfa_required=True).exists()
    add('good' if mfa or not unprotected else 'warn', 'Two-step sign-in for administrators',
        'Required.' if mfa else f'{unprotected} administrator account(s) sign in with a password only.' if unprotected else 'In use.',
        'accounts:admin_security_policies')

    run = JobRun.objects.filter(tenant=tenant).first()
    alive = run and now - run.created_at < timedelta(hours=26)
    add('good' if alive else 'warn', 'Scheduled jobs',
        f'Last run {timezone.localtime(run.created_at):%d %b, %H:%M}.' if run else
        'The scheduler has never run: reminders, expiry and renewals wait for it. See docs/scheduling.md.', 'settings:jobs')

    from apps.notifications import outbox
    worker = outbox.state()
    add('good' if worker['alive'] else 'bad' if worker['waiting'] else 'warn', 'Background worker',
        'Sends emails and push messages.' if worker['alive'] else
        f"Not running: {worker['waiting']} message(s) wait. The web server starts it; see docs/scheduling.md.", 'settings:jobs')

    if settings.CACHE_IS_SHARED:
        problem = cache.problem()
        add('bad' if problem else 'good', 'Redis',
            'Keeps figures ready for all web processes.' if not problem else
            'Redis refuses the user name or password in REDIS_URL. Pages work, but slower.' if problem in ('AuthenticationError', 'NoPermissionError') else
            f'Redis does not answer ({problem}). Pages work, but slower.')

    if settings.DEBUG:
        add('bad', 'Debug mode', 'DEBUG is on. Turn it off on a public server.')
    return checks
