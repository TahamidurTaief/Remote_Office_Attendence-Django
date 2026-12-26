import threading


_state = threading.local()


def set_current_request(request):
    _state.request = request


def get_current_request():
    return getattr(_state, "request", None)


def get_current_user():
    """Who is at work, or None in a command or for a visitor."""
    user = getattr(get_current_request(), "user", None)
    return user if user is not None and user.is_authenticated else None


def request_memo():
    """A dict that lives as long as the current request, for what every line of a page asks again. Outside a request nothing is kept."""
    request = get_current_request()
    return {} if request is None else request.__dict__.setdefault("_ft_memo", {})


def clear_current_request():
    if hasattr(_state, "request"):
        delattr(_state, "request")

