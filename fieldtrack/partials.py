"""Pages without their shell, for navigation inside the open application (static/js/navigation.js).

``<c-app-shell>`` renders only its content when ``request.ft_partial`` is set. Views know nothing about it: for a page visit
the HX-Request header is hidden from them, because many answer that header with a fragment of their page.
"""
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.cache import patch_vary_headers

CONTENT = 'ft-main-content'
ERRORS = {
    403: ('No access', 'You may not open this page. Ask an administrator if you need it.', 'lock'),
    404: ('Not found', 'This page does not exist, or it is not visible to you.', 'search-x'),
}
UNAVAILABLE = ('Something went wrong', 'The page could not be loaded. Nothing was lost; try again in a moment.', 'alert-triangle')


def full_load(url):
    """Tells the browser to open ``url`` as a whole page."""
    return HttpResponse(headers={'HX-Redirect': url, 'Cache-Control': 'private, no-store'})


class PartialPageMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        meta = request.META
        htmx = meta.get('HTTP_HX_REQUEST') == 'true' and meta.get('HTTP_HX_HISTORY_RESTORE_REQUEST') != 'true'
        target = meta.get('HTTP_HX_TARGET', '')
        visit = htmx and target == CONTENT
        # A list that swaps itself picks its part out of the page (hx-select): it needs no shell either.
        request.ft_partial = visit or bool(htmx and target)
        request.ft_prefetch = meta.get('HTTP_X_FT_PREFETCH') == '1'
        request.ft_shell_type = None  # set by the shell when it renders
        if visit:
            meta.pop('HTTP_HX_REQUEST')
        response = self.get_response(request)
        if visit:
            response = self.finish(request, response)
        if response.get('Content-Type', '').startswith('text/html'):
            patch_vary_headers(response, ('HX-Request', 'HX-Target', 'HX-History-Restore-Request'))
        return response

    def finish(self, request, response):
        status, here = response.status_code, request.get_full_path()
        if response.has_header('HX-Redirect'):
            return response
        if 300 <= status < 400:
            location = response.get('Location', '')
            # The browser follows redirects by itself, but not to other sites.
            return full_load(location) if location.startswith(('http://', 'https://', '//')) and not self.is_local(request, location) else response
        shown = request.ft_shell_type
        if shown is None and status >= 400:
            title, text, icon = ERRORS.get(status, UNAVAILABLE)
            try:
                response = render(request, 'partials/page_error.html', {'title': title, 'text': text, 'icon': icon, 'path': here}, status=status)
            except Exception:  # what broke the page may break this one too; a whole page load shows the plain error page
                return full_load(here)
        elif shown is None or shown != request.META.get('HTTP_X_FT_SHELL', shown):
            # Sign-in pages, downloads and the other shell: only a real page load is right.
            return full_load(here if request.method == 'GET' else request.path)
        response['X-FT-Page'] = '1'
        response['Cache-Control'] = 'private, no-store'
        return response

    @staticmethod
    def is_local(request, location):
        from django.utils.http import url_has_allowed_host_and_scheme
        return url_has_allowed_host_and_scheme(location, allowed_hosts={request.get_host()})
