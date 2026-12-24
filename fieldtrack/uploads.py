"""One gate for every uploaded file.

Pillow 13.0.0 has an open advisory (CVE-2026-137940) without a fixed release, and rarely used decoders are where image
bugs live. So only JPEG, PNG and WebP can be decoded at all, very large images are refused before they are unpacked, and
every stored photo is written anew: nothing but its pixels is kept, which also drops the GPS position phones embed.
"""
import io
import os
import zipfile

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db.models import FileField, ImageField
from django.db.models.signals import pre_save

MB = 1024 * 1024
MAX_PIXELS = 50_000_000  # a 50 megapixel phone photo
FORMATS = ('JPEG', 'PNG', 'WEBP')
IMAGES = {'jpg': 'JPEG', 'jpeg': 'JPEG', 'png': 'PNG', 'webp': 'WEBP'}
OFFICE = {'docx': 'word/', 'xlsx': 'xl/', 'pptx': 'ppt/'}
DOCUMENTS = (*IMAGES, 'pdf')
ALL_TYPES = (*DOCUMENTS, *OFFICE)


def lock_down_pillow():
    """Remove every other decoder for the whole process, so code that calls Image.open() itself is covered too."""
    from PIL import Image
    Image.init()
    Image.ID[:] = [name for name in Image.ID if name in FORMATS]
    for name in [name for name in Image.OPEN if name not in FORMATS]:
        del Image.OPEN[name]
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS // 2  # Pillow warns above this value and refuses above twice as many


def extension_of(name):
    return os.path.splitext(name or '')[1].lower().lstrip('.')


def open_image(source, formats=FORMATS):
    from PIL import Image
    image = Image.open(source, formats=list(formats))
    if image.width * image.height > MAX_PIXELS:
        raise ValueError('Too many pixels')
    return image


def check_upload(upload, *, allowed=ALL_TYPES, max_bytes=10 * MB):
    """Raise ValidationError unless the content of ``upload`` is what its name says."""
    extension = extension_of(upload.name)
    if extension not in allowed:
        raise ValidationError(f'{os.path.basename(upload.name)}: allowed file types are {", ".join(allowed).upper()}.')
    if upload.size > max_bytes:
        raise ValidationError(f'{os.path.basename(upload.name)} is larger than {max_bytes // MB} MB.')
    from PIL import Image
    upload.seek(0)
    try:
        if extension in IMAGES:
            with open_image(upload, [IMAGES[extension]]) as image:
                image.verify()
        elif extension == 'pdf':
            if not upload.read(1024).lstrip().startswith(b'%PDF-'):
                raise ValueError
        else:
            with zipfile.ZipFile(upload) as archive:
                names = archive.namelist()
                if not any(name.startswith(OFFICE[extension]) for name in names) or any('vbaProject' in name for name in names):
                    raise ValueError
    except (ValueError, OSError, SyntaxError, zipfile.BadZipFile, Image.DecompressionBombError):
        raise ValidationError(f'{os.path.basename(upload.name)} is not a valid {extension.upper()} file.')
    finally:
        upload.seek(0)


def rewritten(upload):
    """The same picture, encoded by us."""
    from PIL import Image, ImageOps
    name, target = os.path.basename(upload.name), IMAGES[extension_of(upload.name)]
    upload.seek(0)
    try:
        with open_image(upload, [target]) as image:
            image = ImageOps.exif_transpose(image)
            if target == 'JPEG' and image.mode not in ('RGB', 'L'):
                image = image.convert('RGB')
            image.info = {}
            out = io.BytesIO()
            image.save(out, target, **({} if target == 'PNG' else {'quality': 88}))
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        raise ValidationError(f'{name} is not a valid {extension_of(name).upper()} file.')
    return ContentFile(out.getvalue(), name=name)


def _rewrite_new_images(sender, instance, raw=False, **kwargs):
    for field in sender._upload_fields:
        if raw or field.attname not in instance.__dict__:  # deferred
            continue
        stored = getattr(instance, field.name)
        if not stored or stored._committed:
            continue
        if extension_of(stored.name) in IMAGES:
            setattr(instance, field.name, rewritten(stored))
        elif isinstance(field, ImageField):
            raise ValidationError('Use a JPEG, PNG or WebP image.')


def watch_uploads():
    """No view can forget it: every model with a file rewrites newly added photos when it is saved."""
    from django.apps import apps
    from imagekit.models import ProcessedImageField
    for model in apps.get_models():
        fields = [field for field in model._meta.local_fields
                  if isinstance(field, FileField) and not isinstance(field, ProcessedImageField)]  # that one re-encodes itself
        if fields:
            model._upload_fields = fields
            pre_save.connect(_rewrite_new_images, sender=model, dispatch_uid=f'rewrite-uploads-{model._meta.label}')
