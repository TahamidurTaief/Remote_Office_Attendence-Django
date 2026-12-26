from django import template

from apps.accounts.nav_badges import get_badges

register = template.Library()


@register.simple_tag(takes_context=True)
def unread_announcements(context):
    """The counter of the menu, from the same cache entry, so it costs a page nothing."""
    user = context['request'].user
    return get_badges(user, 'staff').get('announcements', 0) if user.is_authenticated else 0
