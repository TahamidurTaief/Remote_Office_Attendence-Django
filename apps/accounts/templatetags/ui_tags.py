"""Formatting and link helpers shared by every template."""
import json
from html import unescape
import re
from datetime import datetime

from django import template
from django.utils import dateformat, timezone
from django.utils.html import conditional_escape
from django.utils.safestring import mark_safe

from apps.tenants.app_settings import DATE_FORMATS, TIME_FORMATS, company_profile
from apps.tenants.formatting import format_money

register = template.Library()


@register.simple_tag(takes_context=True)
def page_base(context, param='page'):
    """Query string of the current page, minus the page number, ending in ``page=``."""
    request = context.get('request')
    if request is None:
        return f'?{param}='
    query = request.GET.copy()
    query.pop(param, None)
    query.pop('partial', None)
    encoded = query.urlencode()
    return f'?{encoded}&{param}=' if encoded else f'?{param}='


@register.filter
def page_window(current, total):
    """Page numbers to show: all up to seven, else the first, the last and the ones around the current page; 0 is a gap."""
    if total <= 7:
        return list(range(1, total + 1))
    shown = {1, total, current - 1, current, current + 1}
    shown |= {2, 3, 4} if current <= 3 else set()
    shown |= {total - 1, total - 2, total - 3} if current >= total - 2 else set()
    numbers, last = [], 0
    for number in sorted(number for number in shown if 1 <= number <= total):
        numbers += [0] if number - last > 1 else []
        numbers.append(number)
        last = number
    return numbers


@register.filter
def active_groups(items):
    """Keys of the open dropdown and nested group, as a JS object literal."""
    group = next((item for item in items if item['active'] and item['children']), None)
    nested = next((child for child in group['children'] if child['active'] and child['children']), None) if group else None
    return json.dumps({'group': group['key'] if group else '', 'nested': nested['key'] if nested else ''})


@register.filter
def cap_badge(count):
    """Counts above 99 read "99+" so they never squeeze the label."""
    try:
        return '99+' if int(count) > 99 else count
    except (TypeError, ValueError):
        return count


@register.filter
def money(value, currency=''):
    """``{{ amount|money }}`` -> ``৳ 12,45,000``, in the currency and grouping of the company profile."""
    profile = company_profile()
    return format_money(value, currency=currency or profile['currency'],
                        grouping='thousand' if profile['digit_grouping'] == 'western' else 'lakh')


def _format_date(value, pattern):
    if not value:
        return ''
    if isinstance(value, datetime) and timezone.is_aware(value):
        value = timezone.localtime(value)
    return dateformat.format(value, pattern)


@register.filter
def ft_date(value):
    """Date in the company format, for example 23 Dec 2026."""
    return _format_date(value, DATE_FORMATS.get(company_profile()['date_format'], 'd M Y'))


@register.filter
def ft_time(value):
    if not value:
        return ''
    if not isinstance(value, datetime):
        return dateformat.time_format(value, TIME_FORMATS.get(company_profile()['time_format'], 'g:i A'))
    return _format_date(value, TIME_FORMATS.get(company_profile()['time_format'], 'g:i A'))


@register.filter
def ft_datetime(value):
    return f'{ft_date(value)}, {ft_time(value)}' if value else ''


def _navigation(request, shell):
    """Tree of this request, built once for the sidebar and for the page state."""
    from apps.accounts.nav_badges import get_badges
    from apps.accounts.navigation import build_navigation, pinned_navigation

    shell = 'staff' if shell == 'staff' else 'admin'
    kept = getattr(request, '_navigation', None)
    if kept is None:
        kept = request._navigation = {}
    if shell not in kept:
        match = getattr(request, 'resolver_match', None)
        view_name = getattr(request, 'nav_view_name', None) or getattr(match, 'view_name', '')
        pins = pinned_navigation(request.user) if shell == 'admin' and not getattr(request, 'ft_partial', False) else []
        kept[shell] = {'items': build_navigation(request.user, shell, view_name, get_badges(request.user, shell), {pin['key'] for pin in pins}),
                       'pins': pins}
    return kept[shell]


def _bottom_tab(view_name):
    """Which tab of the phone's bottom bar a staff page belongs to."""
    for prefix, tab in (('leave:', 'leave'), ('staff:my_', 'tasks'), ('staff:attendance', 'attendance'), ('staff:check_in', 'attendance'),
                        ('staff:field_visit', 'attendance'), ('staff:home', 'home'), ('crm:', ''), ('staff:', 'profile'), ('expense:', 'profile'),
                        ('payroll:', 'profile'), ('accounts:', 'profile')):
        if view_name.startswith(prefix):
            return tab
    return ''


def sidebar_state(request, shell):
    """Which entry of the sidebar is open, and the counters next to its entries."""
    nav, badges = {'key': '', 'group': '', 'nested': ''}, {}

    def walk(items, parents=()):
        for item in items:
            if item['badge']:
                badges[item['key']] = cap_badge(item['badge'])
            if item['active'] and not item['children']:
                nav.update(key=item['key'], group=parents[0] if parents else '', nested=parents[1] if len(parents) > 1 else '')
            walk(item['children'], (*parents, item['key']))
    if request.user.is_authenticated:
        walk(_navigation(request, shell)['items'])
    return nav, badges


@register.simple_tag(takes_context=True)
def page_state(context, title='', shell='admin'):
    """What the shell has to know about the page inside it; read by static/js/navigation.js. Text is escaped by json_script."""
    from django.utils.html import json_script

    request = context['request']
    shell = 'staff' if shell == 'staff' else 'admin'
    request.ft_shell_type = shell
    title = unescape(str(title or 'FieldTrack'))  # component attributes arrive escaped
    nav, badges = sidebar_state(request, shell)
    # A page fetched ahead of the click must not use up the messages meant for the next real page.
    waiting = context.get('messages') or []
    if getattr(request, 'ft_prefetch', False):
        waiting = []
        if hasattr(request, '_messages'):
            request._messages.used = False  # also when a component of the page has read them
    view_name = getattr(getattr(request, 'resolver_match', None), 'view_name', '') or ''
    request.ft_tab = _bottom_tab(view_name) if shell == 'staff' else ''
    return json_script({
        'title': title if 'FieldTrack' in title else f'{title} | FieldTrack', 'heading': title.replace(' | FieldTrack', ''),
        'shell': shell, 'nav': nav, 'badges': badges, 'tab': request.ft_tab,
        'audit': context.get('current_audit_url') or '', 'messages': [
            {'text': str(item), 'type': item.level_tag if item.level_tag in ('error', 'warning', 'success') else 'info'} for item in waiting],
    }, 'ft-page-state')


@register.simple_tag(takes_context=True)
def sidebar_navigation(context, shell='admin'):
    """Everything the sidebar renders: ``items`` and ``pins``."""
    request = context.get('request')
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return {'items': [], 'pins': []}
    return _navigation(request, shell)


def _pages(items):
    for item in items:
        if item['url']:
            yield item
        yield from _pages(item['children'])


@register.simple_tag(takes_context=True)
def nav_links(context, *keys):
    """Entries of the admin sidebar by key, in this order, without those the user may not open."""
    pages = {page['key']: page for page in _pages(_navigation(context['request'], 'admin')['items'])}
    return [pages[key] for key in keys if key in pages]


@register.simple_tag(takes_context=True)
def nav_url(context, key):
    """Address of one sidebar entry, empty when the user may not open it."""
    links = nav_links(context, key)
    return links[0]['url'] if links else ''


@register.filter
def styled(field):
    """Render a bound form field with the design-system class and its error/help wiring."""
    widget = field.field.widget
    kind = getattr(widget, 'input_type', '')
    if kind in ('checkbox', 'radio'):
        css = 'ft-checkbox mt-0.5'
    else:
        css = 'ft-input'
    attrs = {'class': f"{css} {widget.attrs.get('class', '')}".strip()}
    if field.errors:
        attrs.update({'aria-invalid': 'true', 'aria-describedby': f'{field.id_for_label}-error'})
    elif field.help_text:
        attrs['aria-describedby'] = f'{field.id_for_label}-help'
    return field.as_widget(attrs=attrs)


@register.simple_tag(takes_context=True)
def settings_navigation(context):
    """Pages of the Settings group this person may open, as one flat list."""
    from django.urls import reverse
    from apps.accounts.navigation import build_navigation
    request = context.get('request')
    if request is None or not request.user.is_authenticated:
        return []
    view_name = request.resolver_match.view_name if request.resolver_match else ''
    links = []

    def flatten(items):
        for item in items:
            if item['children']:
                flatten(item['children'])
            else:
                links.append(item)

    for group in build_navigation(request.user, view_name=view_name):
        if group['key'] == 'settings':
            flatten(group['children'])
    home = view_name == 'settings:home'
    if home:
        links = [{**link, 'active': False} for link in links]
    return [{'url': reverse('settings:home'), 'label': 'Overview', 'icon': 'activity', 'active': home}, *links]


@register.simple_tag(takes_context=True)
def query_with(context, **changes):
    """Query string of this page with ``changes`` applied; an empty value removes a key. The page number is dropped."""
    query = context['request'].GET.copy()
    query.pop('page', None)
    query.pop('export', None)
    for name, value in changes.items():
        if value in (None, ''):
            query.pop(name, None)
        else:
            query[name] = value
    return f'?{query.urlencode()}'


@register.filter
def trim_zeros(value):
    """``5.00`` -> ``5``, ``7.50`` -> ``7.5``."""
    text = str(value if value is not None else '')
    return text.rstrip('0').rstrip('.') if '.' in text else text


@register.filter
def phone(value):
    from apps.crm.phones import display_phone
    return display_phone(value)


_OPTION = re.compile(r'<option\b([^>]*?)(\s*/?)>', re.I)


@register.simple_tag
def choose(options, value):
    """The <option> elements with the one that has this value selected, unless the page selected one itself."""
    value, html = unescape(str('' if value is None else value)), conditional_escape(options)  # cotton hands values over escaped
    if not value or re.search(r'<option\b[^>]*\sselected\b', html, re.I):
        return html

    def mark(match):
        found = re.search(r'\svalue="([^"]*)"', match.group(1))
        return f'<option{match.group(1)} selected>' if found and unescape(found.group(1)) == value else match.group(0)
    return mark_safe(_OPTION.sub(mark, html))


@register.simple_tag(takes_context=True)
def can_manage(context, codename, employee=None):
    """
    Whether an admin add/edit/delete/approve button leads anywhere for this user.

        {% can_manage 'leave.edit' req.employee as can_edit %}   this person's records
        {% can_manage 'leave.add' as can_add %}                  anybody's records
    """
    from apps.accounts.rbac_models import DataScope
    from apps.attendance.scoping import can_manage_employee, permission_scope
    user = getattr(context.get('request'), 'user', None)
    if not user or not user.is_authenticated:
        return False
    action = codename.rsplit('.', 1)[-1]
    if employee is None:
        return permission_scope(user, codename, action) not in (None, DataScope.OWN)
    return can_manage_employee(user, employee, codename, action)


@register.simple_tag(takes_context=True)
def attendance_request_rights(context, employee):
    """
    What this user may do with a correction, forgotten check-out or overtime request of ``employee``:
    '' (nothing), 'manager' (reporting manager) or 'hr' (attendance.approve covers the employee).
    """
    from apps.attendance.views import check_approval_permissions
    user = getattr(context.get('request'), 'user', None)
    if not user or not user.is_authenticated or (employee.user_id == user.pk and not user.is_superuser):
        return ''
    is_manager, is_hr = check_approval_permissions(user, employee)
    return 'hr' if is_hr else 'manager' if is_manager else ''


@register.simple_tag(takes_context=True)
def can_company_wide(context, codename):
    """For settings that apply to every branch, such as leave types."""
    from apps.attendance.scoping import is_company_wide, permission_scope
    return is_company_wide(permission_scope(getattr(context.get('request'), 'user', None), codename, codename.rsplit('.', 1)[-1]))


@register.simple_tag(takes_context=True)
def can_see(context, codename):
    from apps.attendance.scoping import permission_scope
    return permission_scope(getattr(context.get('request'), 'user', None), codename, codename.rsplit('.', 1)[-1]) is not None
