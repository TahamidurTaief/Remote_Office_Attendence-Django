"""Answers to htmx requests in one form.

    return hx(render(...), toast='Saved.', close_modal=True, refresh=True)
    return hx(redirect_to=reverse('employees:department_list'), toast='Saved.')

The browser side of these events is in static/js/navigation.js.
"""
import json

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


def oob(request, element_id, template, context=None):
    """A rendered template that replaces the content of ``element_id``, wherever the answer itself goes."""
    return format_html('<div id="{}" hx-swap-oob="innerHTML">{}</div>', element_id, render_to_string(template, context or {}, request=request))
