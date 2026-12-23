"""Uploads: three image formats, limited size, checked by content and written anew."""
import io
from unittest import mock

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from PIL import Image

from apps.tenants.models import CompanyConfiguration, Tenant
from fieldtrack import uploads

MARKER = b'<script>alert(1)</script>'


def picture(kind='JPEG', size=(40, 20), **options):
    out = io.BytesIO()
    Image.new('RGB', size, 'red').save(out, kind, **options)
    return out.getvalue()


class DecoderTests(SimpleTestCase):
    def test_only_three_decoders_are_left(self):
        self.assertEqual(set(Image.OPEN), set(uploads.FORMATS))
        for kind in ('GIF', 'BMP', 'TIFF', 'PPM'):
            with self.subTest(kind), self.assertRaises(OSError):
                Image.open(io.BytesIO(picture(kind)))

    def test_image_bombs_are_refused_before_they_are_unpacked(self):
        for size, error in (((9000, 9000), (ValueError, Image.DecompressionBombError)), ((60000, 60000), Image.DecompressionBombError)):
            header = bytearray(picture('PNG'))
            header[16:24] = size[0].to_bytes(4, 'big') + size[1].to_bytes(4, 'big')
            import zlib
            header[29:33] = zlib.crc32(bytes(header[12:29])).to_bytes(4, 'big')
            with self.subTest(size), self.assertRaises(error):
                uploads.open_image(io.BytesIO(bytes(header)))
            with self.subTest(size), self.assertRaises(ValidationError):
                uploads.check_upload(ContentFile(bytes(header), name='a.png'))


class CheckTests(SimpleTestCase):
    def check(self, name, content, **options):
        uploads.check_upload(SimpleUploadedFile(name, content), **options)

    def test_real_files_pass(self):
        for name, content in (('a.JPG', picture()), ('a.png', picture('PNG')), ('a.webp', picture('WEBP')), ('a.pdf', b'%PDF-1.7 x')):
            with self.subTest(name):
                self.check(name, content)

    def test_everything_else_is_refused(self):
        cases = [('a.html', MARKER), ('a.svg', b'<svg onload="alert(1)"/>'), ('a.gif', picture('GIF')), ('a', picture()), ('a.jpg', MARKER),
                 ('a.png', picture()), ('a.jpg', picture('GIF')), ('a.pdf', MARKER), ('a.docx', b'PK not a zip'), ('a.jpg.exe', picture())]
        for name, content in cases:
            with self.subTest(name), self.assertRaises(ValidationError):
                self.check(name, content)
        with self.assertRaisesMessage(ValidationError, 'larger than'):
            self.check('a.pdf', b'%PDF-' + b'x' * uploads.MB, max_bytes=uploads.MB)


class RewriteTests(TestCase):
    """Saving any model with a file goes through the gate, whichever view did it."""

    def setUp(self):
        tenant = Tenant.objects.create(name='Pictures', slug='pictures')
        self.company = CompanyConfiguration.objects.get_or_create(tenant=tenant, defaults={'company_name': 'P'})[0]

    def stored(self, name, content):
        self.company.logo = SimpleUploadedFile(name, content)
        self.company.save()
        with self.company.logo.open('rb') as handle:
            return handle.read()

    def test_hidden_content_and_camera_data_are_dropped_and_rotation_is_kept(self):
        exif = Image.Exif()
        exif[0x0112], exif[0x010F] = 6, 'SecretCamera'  # turned by 90 degrees
        for name, kind in (('a.jpg', 'JPEG'), ('a.webp', 'WEBP'), ('a.png', 'PNG')):
            with self.subTest(kind):
                saved = self.stored(name, picture(kind, exif=exif) + MARKER)
                self.assertNotIn(MARKER, saved)
                self.assertNotIn(b'SecretCamera', saved)
                with Image.open(io.BytesIO(saved)) as image:
                    self.assertEqual((image.format, image.size), (kind, (20, 40)))

    def test_a_disguised_file_is_not_stored(self):
        for name, content in (('a.jpg', MARKER), ('a.svg', b'<svg/>'), ('a.png', picture())):
            with self.subTest(name), self.assertRaises(ValidationError):
                self.stored(name, content)

    def test_an_unchanged_file_is_left_alone(self):
        self.stored('a.jpg', picture())
        with mock.patch.object(uploads, 'rewritten') as rewrite:
            CompanyConfiguration.objects.get(pk=self.company.pk).save()
        rewrite.assert_not_called()

    def test_every_model_with_a_file_is_watched(self):
        from django.apps import apps
        from django.db.models import FileField
        from imagekit.models import ProcessedImageField
        for model in apps.get_models():
            files = [field for field in model._meta.local_fields if isinstance(field, FileField) and not isinstance(field, ProcessedImageField)]
            self.assertEqual(getattr(model, '_upload_fields', []) if files else [], files, model._meta.label)
