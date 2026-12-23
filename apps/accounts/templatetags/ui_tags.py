"""Formatting and link helpers shared by every template."""
import json
from datetime import datetime

from django import template
from django.utils import dateformat, timezone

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


@register.simple_tag(takes_context=True)
def sidebar_navigation(context, shell='admin'):
    """Everything the sidebar renders: ``items`` and ``pins``."""
    from apps.accounts.nav_badges import get_badges
    from apps.accounts.navigation import build_navigation, pinned_navigation

    request = context.get('request')
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return {'items': [], 'pins': []}
    shell = 'staff' if shell == 'staff' else 'admin'
    match = getattr(request, 'resolver_match', None)
    view_name = getattr(request, 'nav_view_name', None) or getattr(match, 'view_name', '')
    pins = pinned_navigation(user) if shell == 'admin' else []
    return {
        'items': build_navigation(user, shell, view_name, get_badges(user, shell),
                                  {pin['key'] for pin in pins}),
        'pins': pins,
    }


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
