"""SMTP backend that prefers the server entered in Settings over the one in the environment."""
from django.conf import settings
from django.core.mail.backends.smtp import EmailBackend


class CompanyEmailBackend(EmailBackend):
    def __init__(self, host=None, **kwargs):
        self.sender = ''
        if host is None:
            from apps.tenants.app_settings import get_setting, section_values
            values = section_values('notifications')
            self.sender = values['from_email']
            if values['smtp_host']:
                host = values['smtp_host']
                kwargs.update(
                    port=values['smtp_port'],
                    username=values['smtp_username'],
                    password=get_setting('notifications.smtp_password'),
                    use_tls=values['smtp_security'] == 'tls',
                    use_ssl=values['smtp_security'] == 'ssl',
                )
        super().__init__(host=host, **kwargs)

    def send_messages(self, email_messages):
        for message in email_messages or []:
            if self.sender and message.from_email == settings.DEFAULT_FROM_EMAIL:
                message.from_email = self.sender
        return super().send_messages(email_messages)
