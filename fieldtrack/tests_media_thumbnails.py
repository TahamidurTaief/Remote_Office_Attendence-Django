import shutil
import tempfile
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from apps.attendance.models import Attendance
from apps.employees.models import EmployeeProfile


class ThumbnailTests(TestCase):
    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        settings = override_settings(MEDIA_ROOT=root)
        settings.enable()
        self.addCleanup(settings.disable)
        User = get_user_model()
        self.owner, self.stranger = [User.objects.create_user(email=f'{n}@example.com', password='x-Unit-7788') for n in ('owner', 'stranger')]
        # A profile creates its employee record, which copies the phone.
        profile = EmployeeProfile.objects.create(user=self.owner, employee_id='T1', full_name='Owner', phone='01711000001', joined_date=timezone.localdate())
        self.attendance = Attendance.objects.create(employee=profile, date=timezone.localdate())
        self.attendance.photo.save('me.jpg', ContentFile(self.jpeg()))
        self.url = self.attendance.photo.url

    def jpeg(self):
        buffer = BytesIO()
        Image.effect_noise((1200, 900), 60).convert('RGB').save(buffer, 'JPEG')
        return buffer.getvalue()

    def test_owner_gets_a_small_privately_cached_image(self):
        self.client.force_login(self.owner)
        full = b''.join(self.client.get(self.url).streaming_content)
        response = self.client.get(self.url, {'thumb': 1})
        body = b''.join(response.streaming_content)
        self.assertEqual(response['Content-Type'], 'image/webp')
        self.assertEqual(response['Cache-Control'], 'private, max-age=86400')
        self.assertLess(len(body) * 10, len(full))
        again = self.client.get(self.url, {'thumb': 1}, headers={'If-None-Match': response['ETag']})
        self.assertEqual(again.status_code, 304)

    def test_thumbnails_need_the_same_access_as_the_photo(self):
        self.assertEqual(self.client.get(self.url, {'thumb': 1}).status_code, 403)
        self.client.force_login(self.owner)
        etag = self.client.get(self.url, {'thumb': 1})['ETag']
        self.client.force_login(self.stranger)
        response = self.client.get(self.url, {'thumb': 1}, headers={'If-None-Match': etag})
        self.assertEqual(response.status_code, 403)
        digest = etag.strip('"')
        self.assertEqual(self.client.get(f'/media/thumbnails/{digest[:2]}/{digest}.webp').status_code, 404)

    def test_faces_in_lists_are_small(self):
        name = self.attendance.photo.storage.save('employees/photos/face.jpg', ContentFile(self.jpeg()))
        self.client.force_login(self.owner)
        response = self.client.get(f'/media/{name}', {'thumb': 1})
        self.assertEqual(response['Content-Type'], 'image/webp')
        html = render_to_string('cotton/avatar.html', {'src': f'/media/{name}'})
        self.assertIn(f'src="/media/{name}?thumb=1"', html)

    def test_a_file_that_is_not_an_image_falls_back_to_the_original(self):
        name = self.attendance.photo.storage.save('attendance/photos/broken.jpg', ContentFile(b'not an image'))
        Attendance.objects.filter(pk=self.attendance.pk).update(photo=name)
        self.attendance.refresh_from_db()
        self.client.force_login(self.owner)
        response = self.client.get(self.attendance.photo.url, {'thumb': 1})
        self.assertEqual(response.status_code, 200)

    def test_unknown_files_are_not_public(self):
        self.assertEqual(self.client.get('/media/something/else.pdf').status_code, 403)
        self.assertEqual(self.client.get('/media/cache/attendance/photos/x.jpg').status_code, 404)

    def test_correction_attachments_open_for_their_owner_only(self):
        from apps.attendance.models import AttendanceCorrectionRequest
        request = AttendanceCorrectionRequest.objects.create(attendance=self.attendance, reason='x')
        request.attachment.save('proof.pdf', ContentFile(b'%PDF-1.4'))
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(request.attachment.url).status_code, 200)
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(request.attachment.url).status_code, 403)
