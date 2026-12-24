"""Answers to htmx requests in one form.

    return hx(render(...), toast='Saved.', close_modal=True, refresh=True)
    return hx(redirect_to=reverse('employees:department_list'), toast='Saved.')

The browser side of these events is in static/js/navigation.js.
"""
import json

from django.contrib import messages
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.utils.html import format_html


def hx(response=None, *, toast='', kind='success', close_modal=False, refresh=False, trigger=None, push_url='', redirect_to=''):
    response = HttpResponse(status=200 if redirect_to else 204) if response is None else response
    events = dict(trigger or {})
    if toast:
        events['ft:toast'] = {'message': str(toast), 'type': kind}
    if close_modal:
        events['ft:close-modal'] = {'id': close_modal} if isinstance(close_modal, str) else {}
    if refresh:
        events['ft:refresh-list'] = {}
    if events:
        response['HX-Trigger'] = json.dumps(events)  # ASCII only, so any language fits into a header
    if push_url:
        response['HX-Push-Url'] = str(push_url)
    if redirect_to:
        response['HX-Redirect'] = str(redirect_to)
    return response


def wants_row(request):
    """An action pressed in a list that wants its own row back. For page visits partials.py has removed the header."""
    return request.headers.get('HX-Request') == 'true'


def changed(request, response=None, *, toast='', kind='success', counts=None, shell='admin', trigger=None, **options):
    """Answer after one record was changed in place: its new row, what happened, and every counter that shows it.

    Without ``toast``, messages the action has left with ``messages.success()`` and the like are shown.
    """
    from apps.accounts.nav_badges import invalidate
    from apps.accounts.templatetags.ui_tags import sidebar_state

    for message in messages.get_messages(request):
        if not toast:
            toast, kind = str(message), 'success' if message.level_tag == 'success' else message.level_tag
    invalidate(request.user.pk)
    events = {'ft:badges': sidebar_state(request, shell)[1], **(trigger or {})}
    if counts:
        events['ft:counts'] = counts
    return hx(response, toast=toast, kind=kind, trigger=events, **options)


def refused(message):
    """The change was not made. The field goes back to what it was (static/js/navigation.js)."""
    return hx(HttpResponse(status=422), toast=message, kind='error')


def oob(request, element_id, template, context=None):
    """A rendered template that replaces the content of ``element_id``, wherever the answer itself goes."""
    return format_html('<div id="{}" hx-swap-oob="innerHTML">{}</div>', element_id, render_to_string(template, context or {}, request=request))
