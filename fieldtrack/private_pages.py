"""Pages of signed-in people belong to them: no proxy may store them and the browser has to ask again before showing them."""
from apps.admin_panel.dashboard_cache import forget


class PrivatePagesMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        user = getattr(request, 'user', None)
        if 'Cache-Control' not in response.headers and user is not None and user.is_authenticated:
            response.headers['Cache-Control'] = 'private, no-cache'
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and user is not None and user.is_authenticated:
            forget(user)
        return response
