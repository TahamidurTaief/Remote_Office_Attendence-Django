import logging

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

logger = logging.getLogger(__name__)


def build_account_setup_url(user, request=None):
    """Generate a single-use, time-limited account setup URL for an invited user."""
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    path = reverse('accounts:account_setup_confirm', kwargs={'uidb64': uidb64, 'token': token})
    if request is not None:
        return request.build_absolute_uri(path)
    return path


def send_account_setup_invitation(user, request=None):
    """
    Dispatch an explicit account-setup invitation email so newly imported users
    set their own password instead of using a shared default credential.
    """
    email = (getattr(user, 'email', None) or '').strip()
    if not email or not getattr(user, 'is_active', False):
        return False

    setup_url = build_account_setup_url(user, request=request)
    from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@fieldtrack.local')
    subject = 'Set up your FieldTrack account'
    message = (
        'Your FieldTrack employee account has been created.\n\n'
        'Please complete your account setup and choose your password using the link below:\n'
        f'{setup_url}\n\n'
        'This link is single-use and expires automatically.'
    )
    send_mail(subject, message, from_email, [email], fail_silently=False)
    logger.info("Dispatched account setup invitation for user_id=%s", user.pk)
    return True
