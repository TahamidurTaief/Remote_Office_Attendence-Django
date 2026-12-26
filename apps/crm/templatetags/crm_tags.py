from django import template
from django.core.cache import cache

from apps.accounts.viewer import viewer_key
from apps.crm.services.today import summary
from apps.tenants.context import get_user_tenant

register = template.Library()


@register.simple_tag(takes_context=True)
def crm_today(context):
    """CRM numbers for a dashboard, or None. One minute old at most."""
    user = getattr(context.get('request'), 'user', None)
    if user is None or not user.is_authenticated:
        return None
    key = f'crm:today:v2:{viewer_key(user)}'
    data = cache.get(key, False)
    if data is False:
        tenant = get_user_tenant(user)
        data = summary(user, tenant) if tenant else None
        cache.set(key, data, 60)
    return data


@register.simple_tag(takes_context=True)
def crm_undo(context):
    """The record this person deleted on the previous page, once."""
    if getattr(context.get('request'), 'ft_prefetch', False):  # fetched ahead of a click that may never come
        return None
    session = getattr(context.get('request'), 'session', None)
    return session.pop('crm_undo', None) if session is not None and 'crm_undo' in session else None
