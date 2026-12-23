"""Password rules edited in Settings > Sign-in & passwords."""
from django.core.exceptions import ValidationError

from apps.tenants.app_settings import get_setting


class CompanyPasswordValidator:
    def validate(self, password, user=None):
        minimum = get_setting('security.password_min_length')
        if len(password) < minimum:
            raise ValidationError(f'The password must have at least {minimum} characters.', code='password_too_short')
        if get_setting('security.password_require_mixed') and not (
                any(c.isalpha() for c in password) and any(c.isdigit() for c in password)):
            raise ValidationError('The password must contain letters and digits.', code='password_not_mixed')

    def get_help_text(self):
        text = f"At least {get_setting('security.password_min_length')} characters"
        return text + (', with letters and digits.' if get_setting('security.password_require_mixed') else '.')
