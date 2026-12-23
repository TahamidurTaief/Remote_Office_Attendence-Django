"""Uploads: a short list of types, checked by content and not only by name."""
import zipfile

from django.core.exceptions import ValidationError

from ..models import Attachment

MAX_BYTES = 10 * 1024 * 1024
IMAGES = {'jpg': 'JPEG', 'jpeg': 'JPEG', 'png': 'PNG', 'webp': 'WEBP'}
OFFICE = {'docx': 'word/', 'xlsx': 'xl/', 'pptx': 'ppt/'}
ALLOWED = (*IMAGES, *OFFICE, 'pdf')


def check(upload):
    extension = upload.name.rsplit('.', 1)[-1].lower() if '.' in upload.name else ''
    if extension not in ALLOWED:
        raise ValidationError(f'{upload.name}: only photos, PDF, Word, Excel and PowerPoint files can be added.')
    if upload.size > MAX_BYTES:
        raise ValidationError(f'{upload.name} is larger than 10 MB.')
    try:
        if extension in IMAGES:
            from PIL import Image
            with Image.open(upload, formats=[IMAGES[extension]]) as image:
                image.verify()
        elif extension == 'pdf':
            if not upload.read(1024).lstrip().startswith(b'%PDF-'):
                raise ValueError
        else:
            with zipfile.ZipFile(upload) as archive:
                names = archive.namelist()
                if not any(name.startswith(OFFICE[extension]) for name in names) or any('vbaProject' in name for name in names):
                    raise ValueError
    except (ValueError, OSError, SyntaxError, zipfile.BadZipFile):
        raise ValidationError(f'{upload.name} is not a valid {extension.upper()} file.')
    finally:
        upload.seek(0)


def attach(record, kind, upload, *, actor):
    check(upload)
    return Attachment.objects.create(tenant_id=record.tenant_id, file=upload, name=upload.name[-200:], size=upload.size,
                                     created_by=actor, **{kind: record})
