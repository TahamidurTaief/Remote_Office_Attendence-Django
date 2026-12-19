import io
import tempfile
import uuid
from datetime import timedelta
from PIL import Image
from django.test import TestCase, Client, override_settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from apps.employees.models import EmployeeProfile
from apps.branches.models import Branch
from apps.attendance.models import Attendance, AttendancePolicy
from apps.attendance.transaction_service import AttendanceTransactionService, AttendanceTransactionError, validate_uploaded_photo

User = get_user_model()


def make_test_image(width=1280, height=960, fmt='JPEG', color='green'):
    buf = io.BytesIO()
    img = Image.new('RGB', (width, height), color=color)
    img.save(buf, format=fmt)
    buf.seek(0)
    ext = 'jpg' if fmt.upper() == 'JPEG' else fmt.lower()
    content_type = f'image/{ext}' if ext != 'jpg' else 'image/jpeg'
    return SimpleUploadedFile(f'test_{width}x{height}.{ext}', buf.read(), content_type=content_type)


class PhotoPipelineServerValidationTests(TestCase):
    """
    Validates server-side image validation, ImageKit processing,
    MIME type spoofing rejection, and offline bulk sync photo decoders.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._temp_media = tempfile.TemporaryDirectory()
        cls._media_override = override_settings(MEDIA_ROOT=cls._temp_media.name)
        cls._media_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._media_override.disable()
        cls._temp_media.cleanup()
        super().tearDownClass()

    def setUp(self):
        self.user = User.objects.create_user(
            email='phototester@example.com',
            password='TestPassword123!'
        )
        self.branch = Branch.objects.create(
            name='Dhaka HQ',
            address='Dhaka, Bangladesh',
            latitude=23.8103,
            longitude=90.4125
        )
        self.employee = EmployeeProfile.objects.create(
            user=self.user,
            employee_id='EMP-PHOTO-1',
            full_name='Photo Tester',
            phone='01700000099',
            joined_date='2026-01-01',
            branch=self.branch,
            is_active=True
        )
        self.policy = AttendancePolicy.objects.create(
            branch=self.branch,
            photo_required=True,
            geofencing_policy='disabled'
        )

    def test_validate_uploaded_photo_valid_jpeg(self):
        photo = make_test_image(1280, 960, 'JPEG')
        # Should execute cleanly without exception
        validate_uploaded_photo(photo)
        self.assertEqual(photo.tell(), 0)

    def test_validate_uploaded_photo_valid_png_and_webp(self):
        png_photo = make_test_image(640, 480, 'PNG')
        validate_uploaded_photo(png_photo)

        webp_photo = make_test_image(640, 480, 'WEBP')
        validate_uploaded_photo(webp_photo)

    def test_reject_client_spoofed_mime_type(self):
        """A text/script file with spoofed image/jpeg content_type must be rejected."""
        fake_photo = SimpleUploadedFile(
            'malicious.jpg',
            b'<!DOCTYPE html><html><body><h1>Not an image</h1></body></html>',
            content_type='image/jpeg'
        )
        with self.assertRaises(AttendanceTransactionError) as ctx:
            validate_uploaded_photo(fake_photo)
        self.assertIn('invalid or corrupted image', str(ctx.exception).lower())

    def test_reject_photo_exceeding_10mb(self):
        """Files larger than 10MB must be rejected."""
        large_photo = SimpleUploadedFile('huge.jpg', b'0' * (10 * 1024 * 1024 + 1), content_type='image/jpeg')
        with self.assertRaises(AttendanceTransactionError) as ctx:
            validate_uploaded_photo(large_photo)
        self.assertIn('too large', str(ctx.exception).lower())

    def test_enforce_required_photo_policy(self):
        """When photo_required=True, check-in without photo raises AttendanceTransactionError."""
        self.policy.photo_required = True
        self.policy.save()

        data = {
            'latitude': 23.8103,
            'longitude': 90.4125,
            'accuracy': 10,
            'sync_uuid': str(uuid.uuid4())
        }
        with self.assertRaises(AttendanceTransactionError) as ctx:
            AttendanceTransactionService.check_in(self.user, data, photo=None, validate_photo=True)
        self.assertIn('photo is required', str(ctx.exception).lower())

    def test_imagekit_processing_creates_valid_record(self):
        """Uploaded 1280x960 JPEG photo is processed by Django ImageKit and saved to disk."""
        photo = make_test_image(1280, 960, 'JPEG', color='blue')
        sync_uuid = str(uuid.uuid4())
        recent_time = (timezone.now() - timedelta(hours=1)).isoformat()
        data = {
            'latitude': 23.8103,
            'longitude': 90.4125,
            'accuracy': 10,
            'sync_uuid': sync_uuid,
            'client_event_time': recent_time
        }
        res = AttendanceTransactionService.check_in(self.user, data, photo=photo, validate_photo=True)
        self.assertTrue(res['success'])

        att = Attendance.objects.get(sync_uuid=sync_uuid)
        self.assertTrue(att.photo)
        self.assertTrue(att.photo.path)

        # ImageKit pipeline formats image as WEBP with max dimension <= 1280
        with Image.open(att.photo.path) as saved_img:
            self.assertEqual(saved_img.format, 'WEBP')
            self.assertLessEqual(max(saved_img.width, saved_img.height), 1280)

    def test_bulk_sync_with_offline_photo_decoding(self):
        """Verifies bulk_sync decodes base64 prepared photo and creates Attendance record."""
        client = Client()
        client.force_login(self.user)

        photo = make_test_image(1280, 720, 'JPEG', color='red')
        import base64
        photo_b64 = 'data:image/jpeg;base64,' + base64.b64encode(photo.read()).decode('ascii')
        sync_uuid = str(uuid.uuid4())

        payload = {
            'items': [{
                'action': 'check_in',
                'uuid': sync_uuid,
                'payload': {
                    'latitude': 23.8103,
                    'longitude': 90.4125,
                    'accuracy': 10,
                    'address': 'Dhaka Office',
                    'sync_uuid': sync_uuid,
                    'client_event_time': (timezone.now() - timedelta(hours=1)).isoformat(),
                    'photo': photo_b64
                }
            }]
        }

        response = client.post('/attendance/bulk-sync/', data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        res_data = response.json()
        self.assertEqual(res_data['results'][0]['status'], 'success')

        att = Attendance.objects.get(sync_uuid=sync_uuid)
        self.assertTrue(att.photo)

    def _count_saved_photos(self):
        import os
        total = 0
        for _, _, files in os.walk(self._temp_media.name):
            total += len(files)
        return total

    def test_stale_office_config_409_no_leak_and_retry_succeeds(self):
        """409 stale office config must not leak a pre-transcoded photo; retry with refreshed config persists evidence once."""
        before_count = self._count_saved_photos()
        photo = make_test_image(1280, 960, 'JPEG', color='purple')
        sync_uuid = str(uuid.uuid4())
        stale_data = {
            'latitude': 23.8103,
            'longitude': 90.4125,
            'accuracy': 10,
            'sync_uuid': sync_uuid,
            'expected_branch_id': self.branch.id + 999,
        }
        with self.assertRaises(AttendanceTransactionError) as ctx:
            AttendanceTransactionService.check_in(self.user, stale_data, photo=photo, validate_photo=True)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self._count_saved_photos(), before_count)

        # Retry with refreshed office config returned by 409 payload and same sync_uuid
        office_cfg = ctx.exception.payload['office_config']
        photo.seek(0)
        fresh_data = {
            'latitude': 23.8103,
            'longitude': 90.4125,
            'accuracy': 10,
            'sync_uuid': sync_uuid,
            'expected_branch_id': office_cfg['branch_id'],
            'expected_office_lat': office_cfg['latitude'],
            'expected_office_lng': office_cfg['longitude'],
            'expected_office_radius': office_cfg['radius_meters'],
        }
        res = AttendanceTransactionService.check_in(self.user, fresh_data, photo=photo, validate_photo=True)
        self.assertTrue(res['success'])
        self.assertEqual(self._count_saved_photos(), before_count + 1)
        att = Attendance.objects.get(sync_uuid=sync_uuid)
        with Image.open(att.photo.path) as saved_img:
            self.assertEqual(saved_img.format, 'WEBP')

    def test_rollback_after_photo_save_cleans_up_file(self):
        """If DB persistence fails after photo_storage.save(), the saved WebP file must be deleted."""
        from unittest.mock import patch
        from apps.attendance.models import AttendanceLocation

        before_count = self._count_saved_photos()
        photo = make_test_image(800, 600, 'JPEG', color='orange')
        sync_uuid = str(uuid.uuid4())
        data = {'latitude': 23.8103, 'longitude': 90.4125, 'accuracy': 10, 'sync_uuid': sync_uuid}

        orig_create = AttendanceLocation.objects.create
        def fail_on_loc(*args, **kwargs):
            raise RuntimeError("simulated DB failure")

        with patch.object(AttendanceLocation.objects, 'create', side_effect=fail_on_loc):
            with self.assertRaises(RuntimeError):
                AttendanceTransactionService.check_in(self.user, data, photo=photo, validate_photo=True)

        self.assertEqual(self._count_saved_photos(), before_count)
        self.assertFalse(Attendance.objects.filter(sync_uuid=sync_uuid).exists())

    def test_duplicate_sync_uuid_retry_does_not_write_extra_photo(self):
        """Retrying check-in with an already-committed sync_uuid is idempotent and writes no extra file."""
        before_count = self._count_saved_photos()
        photo1 = make_test_image(640, 480, 'JPEG', color='teal')
        photo2 = make_test_image(640, 480, 'JPEG', color='yellow')
        sync_uuid = str(uuid.uuid4())
        data = {'latitude': 23.8103, 'longitude': 90.4125, 'accuracy': 10, 'sync_uuid': sync_uuid}

        res1 = AttendanceTransactionService.check_in(self.user, data, photo=photo1, validate_photo=True)
        res2 = AttendanceTransactionService.check_in(self.user, data, photo=photo2, validate_photo=True)
        self.assertEqual(res1['session_id'], res2['session_id'])
        self.assertEqual(self._count_saved_photos(), before_count + 1)

    def test_validation_failure_does_not_write_photo(self):
        """Corrupt or invalid-MIME uploads fail validation with 0 files written."""
        before_count = self._count_saved_photos()
        bad = SimpleUploadedFile('bad.jpg', b'not-an-image', content_type='image/jpeg')
        with self.assertRaises(AttendanceTransactionError) as ctx:
            AttendanceTransactionService.check_in(
                self.user,
                {'latitude': 23.8103, 'longitude': 90.4125, 'accuracy': 10, 'sync_uuid': str(uuid.uuid4())},
                photo=bad,
                validate_photo=True,
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self._count_saved_photos(), before_count)

    def test_exif_orientation_preserved_and_downscaled(self):
        """EXIF Orientation=6 (90 deg CW) on 1600x900 JPEG produces portrait 720x1280 WEBP."""
        img = Image.new('RGB', (1600, 900), color='navy')
        exif = img.getexif()
        exif[274] = 6  # Orientation: Rotate 90 CW
        buf = io.BytesIO()
        img.save(buf, format='JPEG', exif=exif.tobytes())
        photo = SimpleUploadedFile('exif_rot.jpg', buf.getvalue(), content_type='image/jpeg')

        sync_uuid = str(uuid.uuid4())
        res = AttendanceTransactionService.check_in(
            self.user,
            {'latitude': 23.8103, 'longitude': 90.4125, 'accuracy': 10, 'sync_uuid': sync_uuid},
            photo=photo,
            validate_photo=True,
        )
        self.assertTrue(res['success'])
        att = Attendance.objects.get(sync_uuid=sync_uuid)
        with Image.open(att.photo.path) as saved_img:
            self.assertEqual(saved_img.format, 'WEBP')
            self.assertEqual(saved_img.size, (720, 1280))

    def test_check_out_photo_transcoded_to_webp_max_1280_and_cleaned_on_rollback(self):
        """check_out transcodes event_photo before transaction.atomic to <=1280px WEBP and cleans up on failure."""
        from unittest.mock import patch
        from apps.attendance.models import AttendanceLocation

        ci_photo = make_test_image(800, 600, 'JPEG', color='blue')
        AttendanceTransactionService.check_in(
            self.user,
            {'latitude': 23.8103, 'longitude': 90.4125, 'accuracy': 10, 'sync_uuid': str(uuid.uuid4())},
            photo=ci_photo,
            validate_photo=True,
        )

        before_count = self._count_saved_photos()
        fail_photo = make_test_image(2000, 1000, 'JPEG', color='red')
        fail_sync_uuid = str(uuid.uuid4())

        def fail_on_loc(*args, **kwargs):
            raise RuntimeError("simulated checkout DB failure")

        with patch.object(AttendanceLocation.objects, 'create', side_effect=fail_on_loc):
            with self.assertRaises(RuntimeError):
                AttendanceTransactionService.check_out(
                    self.user,
                    {'latitude': 23.8103, 'longitude': 90.4125, 'accuracy': 10, 'sync_uuid': fail_sync_uuid},
                    photo=fail_photo,
                    validate_photo=True,
                )

        self.assertEqual(self._count_saved_photos(), before_count)
        self.assertFalse(AttendanceLocation.objects.filter(sync_uuid=fail_sync_uuid).exists())

        co_photo = make_test_image(2000, 1000, 'JPEG', color='green')
        co_sync_uuid = str(uuid.uuid4())
        res = AttendanceTransactionService.check_out(
            self.user,
            {'latitude': 23.8103, 'longitude': 90.4125, 'accuracy': 10, 'sync_uuid': co_sync_uuid},
            photo=co_photo,
            validate_photo=True,
        )
        self.assertTrue(res['success'])
        loc = AttendanceLocation.objects.get(sync_uuid=co_sync_uuid)
        self.assertTrue(loc.event_photo.name.endswith('.webp'))
        with Image.open(loc.event_photo.path) as saved_img:
            self.assertEqual(saved_img.format, 'WEBP')
            self.assertLessEqual(max(saved_img.size), 1280)

    def test_field_visit_photo_transcoded_to_webp_max_1280_and_cleaned_on_rollback(self):
        """field_visit stores pre-transcoded <=1280px WEBP to storage and deletes file if DB transaction fails."""
        from unittest.mock import patch
        from apps.attendance.models import AttendanceLocation

        before_count = self._count_saved_photos()
        fail_photo = make_test_image(2400, 1200, 'PNG', color='purple')
        fail_sync_uuid = str(uuid.uuid4())

        def fail_on_loc(*args, **kwargs):
            raise RuntimeError("simulated field_visit DB failure")

        with patch.object(AttendanceLocation.objects, 'create', side_effect=fail_on_loc):
            with self.assertRaises(RuntimeError):
                AttendanceTransactionService.field_visit(
                    self.user,
                    {
                        'latitude': 23.8103,
                        'longitude': 90.4125,
                        'accuracy': 10,
                        'visit_title': 'Site A',
                        'sync_uuid': fail_sync_uuid,
                    },
                    photo=fail_photo,
                    validate_photo=True,
                )

        self.assertEqual(self._count_saved_photos(), before_count)
        self.assertFalse(Attendance.objects.filter(sync_uuid=fail_sync_uuid).exists())

        fv_photo = make_test_image(2400, 1200, 'PNG', color='yellow')
        fv_sync_uuid = str(uuid.uuid4())
        res = AttendanceTransactionService.field_visit(
            self.user,
            {
                'latitude': 23.8103,
                'longitude': 90.4125,
                'accuracy': 10,
                'visit_title': 'Site B',
                'sync_uuid': fv_sync_uuid,
            },
            photo=fv_photo,
            validate_photo=True,
        )
        self.assertTrue(res['success'])
        att = Attendance.objects.get(sync_uuid=fv_sync_uuid)
        self.assertTrue(att.photo.name.endswith('.webp'))
        with Image.open(att.photo.path) as saved_img:
            self.assertEqual(saved_img.format, 'WEBP')
            self.assertLessEqual(max(saved_img.size), 1280)
