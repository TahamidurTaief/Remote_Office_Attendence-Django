"""The normal application on localhost with a few extra pages, for the tests on emulators (see serve.sh). Never for a real server."""
from fieldtrack.settings import *  # noqa: F401,F403

DEBUG = True
ALLOWED_HOSTS = ['localhost', '127.0.0.1']
ROOT_URLCONF = 'app_test_urls'
EMAIL_BACKEND = 'django.core.mail.backends.dummy.EmailBackend'
