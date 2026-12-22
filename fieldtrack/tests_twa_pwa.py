import json
import os
from unittest.mock import patch

from django.conf import settings
from django.test import Client, TestCase


class TWAPWAManifestAndAssetLinksTests(TestCase):
    def setUp(self):
        self.client = Client()

    def test_manifest_view_matches_static_manifest_single_source(self):
        manifest_path = os.path.join(settings.BASE_DIR, 'static', 'manifest.json')
        with open(manifest_path, 'r', encoding='utf-8') as f:
            expected = json.load(f)

        response = self.client.get('/manifest.json')
        self.assertEqual(response.status_code, 200)
        data = response.json()

        self.assertEqual(data, expected)
        self.assertEqual(data['name'], 'Signtech Track')
        self.assertEqual(data['short_name'], 'Signtech')
        self.assertEqual(data['orientation'], 'portrait')
        self.assertEqual(data['display'], 'standalone')
        self.assertEqual(data['lang'], 'en')
        self.assertEqual(data['theme_color'], '#1877F2')
        self.assertEqual(data['background_color'], '#0F172A')
        self.assertTrue(data.get('id'))
        self.assertTrue(data.get('categories'))

        purposes = {icon.get('purpose') for icon in data.get('icons', [])}
        self.assertIn('any', purposes)
        self.assertIn('maskable', purposes)
        self.assertIn('monochrome', purposes)

    def test_assetlinks_logs_warning_when_placeholder_fingerprint(self):
        with patch.dict(os.environ, {'TWA_SHA256_FINGERPRINT': 'REPLACE_WITH_REAL_SHA256_FINGERPRINT'}):
            with self.assertLogs('fieldtrack.urls', level='WARNING') as cm:
                response = self.client.get('/.well-known/assetlinks.json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any('TWA_SHA256_FINGERPRINT' in msg for msg in cm.output))
        payload = response.json()
        self.assertEqual(payload[0]['target']['package_name'], 'bd.com.athome.attendence.twa')
