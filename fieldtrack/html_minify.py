"""Drops template indentation from HTML responses (often a third of a page)."""
import re

# These elements keep their text exactly as written.
_VERBATIM = re.compile(rb'(<(pre|textarea|script|style)\b.*?</\2\s*>)', re.S | re.I)
# Blank lines stay: notes shown with white-space: pre-line rely on them.
_INDENT = re.compile(rb'\n[ \t]+')
# Next to a tag they come from the templates (comments, {% if %} lines): one line break is enough there.
_AFTER_TAG, _BEFORE_TAG = re.compile(rb'>\n{2,}'), re.compile(rb'\n{2,}(?=<)')
_CLASSES = re.compile(rb'(?<=[ \n]class=")[^"]*')  # {% if %} branches leave gaps between the names
_COMMENT = re.compile(rb'<!--(?!\[).*?-->', re.S)


def strip_indentation(content):
    parts = _VERBATIM.split(content)
    # split() yields: text, verbatim element, its tag name, text, ...
    for index in range(0, len(parts), 3):
        text = _INDENT.sub(b'\n', _COMMENT.sub(b'', parts[index]))
        text = _CLASSES.sub(lambda found: b' '.join(found[0].split()), text)
        parts[index] = _BEFORE_TAG.sub(b'\n', _AFTER_TAG.sub(b'>\n', text))
    return b''.join(part for index, part in enumerate(parts) if index % 3 != 2)


class HtmlWhitespaceMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if (not response.streaming and response.get('Content-Type', '').startswith('text/html')
                and not response.has_header('Content-Encoding')):
            response.content = strip_indentation(response.content)
            if response.has_header('Content-Length'):
                response['Content-Length'] = str(len(response.content))
        return response
