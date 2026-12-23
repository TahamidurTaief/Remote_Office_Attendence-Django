"""Drops template indentation from HTML responses (often a third of a page)."""
import re

# These elements keep their text exactly as written.
_VERBATIM = re.compile(rb'(<(pre|textarea|script|style)\b.*?</\2\s*>)', re.S | re.I)
# Blank lines stay: notes shown with white-space: pre-line rely on them.
_INDENT = re.compile(rb'\n[ \t]+')


def strip_indentation(content):
    parts = _VERBATIM.split(content)
    # split() yields: text, verbatim element, its tag name, text, ...
    for index in range(0, len(parts), 3):
        parts[index] = _INDENT.sub(b'\n', parts[index])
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
