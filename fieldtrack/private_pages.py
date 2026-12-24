"""Pages of signed-in people belong to them: no proxy and no browser keeps a copy."""
from apps.admin_panel.dashboard_cache import forget


class PrivatePagesMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        user = getattr(request, 'user', None)
        if 'Cache-Control' not in response.headers and user is not None and user.is_authenticated:
            # no-store also keeps a page out of the memory behind the Back button, where the next person on the phone would find it.
            page = response.get('Content-Type', '').startswith('text/html')
            response.headers['Cache-Control'] = 'private, no-store' if page else 'private, no-cache'
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and user is not None and user.is_authenticated:
            forget(user)
        return response
