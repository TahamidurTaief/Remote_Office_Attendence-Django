"""The email of an announcement: the company's name and logo, HTML and plain text. Templates escape what people typed."""
import io
import logging
from email.mime.image import MIMEImage

from django.core.files.storage import default_storage
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

from apps.accounts.templatetags.ui_tags import ft_date
from apps.tenants.app_settings import company_profile
from fieldtrack.uploads import open_image

logger = logging.getLogger(__name__)
LOGO, LOGO_BOX = 'company-logo', (400, 120)


def logo_png(name):
    """Attached to the message: files of the application need a sign-in, and Outlook shows no WebP."""
    if not name:
        return None
    try:
        with default_storage.open(name) as file, open_image(file) as image:
            image = image.convert('RGBA')
            image.thumbnail(LOGO_BOX)
            out = io.BytesIO()
            image.save(out, 'PNG')
            return out.getvalue()
    except Exception as problem:  # the name of the company stands there instead
        logger.warning('The company logo cannot be put into an email (%s).', type(problem).__name__)
        return None


def effective(item):
    first, last = ft_date(item.effective_from), ft_date(item.effective_to)
    if first and last and first != last:
        return f'{first} to {last}'
    return first or (f'until {last}' if last else '')


def build(receipt, reminder=False):
    item, company = receipt.announcement, company_profile(receipt.announcement.tenant)
    logo = logo_png(company['logo'])
    link = item.site.rstrip('/') + item.get_absolute_url() if item.site else ''
    context = {'item': item, 'company': company, 'person': receipt.user, 'reminder': reminder, 'link': link, 'effective': effective(item),
               'logo': f'cid:{LOGO}' if logo else ''}
    marks = f'{"Reminder: " if reminder else ""}{"Urgent: " if item.priority == item.URGENT else ""}'
    subject = ' '.join(f'{marks}{item.title} | {company["name"]}'.split())  # a line break would be a new header
    message = EmailMultiAlternatives(subject, render_to_string('announcements/email/message.txt', context), None, [receipt.user.email])
    message.attach_alternative(render_to_string('announcements/email/message.html', context), 'text/html')
    if logo:
        message.mixed_subtype = 'related'
        image = MIMEImage(logo, 'png')
        image.add_header('Content-ID', f'<{LOGO}>')
        image.add_header('Content-Disposition', 'inline', filename='logo.png')
        message.attach(image)
    return message
