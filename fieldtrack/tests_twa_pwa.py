import json
import os
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse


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
        self.assertEqual(payload[0]['target']['sha256_cert_fingerprints'], [])

    def test_assetlinks_parses_multiple_comma_separated_fingerprints(self):
        with patch.dict(os.environ, {'TWA_SHA256_FINGERPRINT': ' aa:bb:cc , dd:ee:ff '}):
            response = self.client.get('/.well-known/assetlinks.json')
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            payload[0]['target']['sha256_cert_fingerprints'],
            ['AA:BB:CC', 'DD:EE:FF'],
        )

    def test_assetlinks_filters_placeholders_and_empty_entries(self):
        with patch.dict(os.environ, {'TWA_SHA256_FINGERPRINT': 'REPLACE_WITH_KEY, 11:22:33 , , 11:22:33'}):
            response = self.client.get('/.well-known/assetlinks.json')
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload[0]['target']['sha256_cert_fingerprints'], ['11:22:33'])

    def test_twa_manifest_dark_colors_match_web_manifest_background(self):
        manifest_path = os.path.join(settings.BASE_DIR, 'static', 'manifest.json')
        twa_path = os.path.join(settings.BASE_DIR, 'twa-manifest.json')
        with open(manifest_path, 'r', encoding='utf-8') as f:
            web_manifest = json.load(f)
        with open(twa_path, 'r', encoding='utf-8') as f:
            twa_manifest = json.load(f)

        self.assertEqual(web_manifest['background_color'], '#0F172A')
        self.assertEqual(twa_manifest['themeColorDark'], '#0F172A')
        self.assertEqual(twa_manifest['navigationColorDark'], '#0F172A')
        self.assertEqual(twa_manifest['appVersionCode'], 4)
        self.assertEqual(twa_manifest['appVersionName'], '1.2.0')

    def test_login_and_app_shell_have_light_and_dark_theme_color_meta_tags(self):
        light_meta = '<meta name="theme-color" media="(prefers-color-scheme: light)" content="#1877F2">'
        dark_meta = '<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#0F172A">'

        login_response = self.client.get(reverse('accounts:login'))
        self.assertEqual(login_response.status_code, 200)
        login_html = login_response.content.decode('utf-8')
        self.assertIn(light_meta, login_html)
        self.assertIn(dark_meta, login_html)

        User = get_user_model()
        user = User.objects.create_user(
            email='staff@example.com',
            password='TestPassword123!',
            role='staff',
        )
        request = RequestFactory().get('/staff/home/')
        request.user = user
        shell_html = render_to_string(
            'cotton/app-shell.html',
            {'page_title': 'Staff Home', 'shell_type': 'staff'},
            request=request,
        )
        self.assertIn(light_meta, shell_html)
        self.assertIn(dark_meta, shell_html)

    def test_offline_banner_component_renders_once_in_app_shell(self):
        User = get_user_model()
        user = User.objects.create_user(
            email='offline-staff@example.com',
            password='TestPassword123!',
            role='staff',
        )
        request = RequestFactory().get('/staff/home/')
        request.user = user
        shell_html = render_to_string(
            'cotton/app-shell.html',
            {'page_title': 'Staff Home', 'shell_type': 'staff'},
            request=request,
        )

        self.assertEqual(shell_html.count('id="ft-offline-banner"'), 1)
        self.assertIn('env(safe-area-inset-top', shell_html)
        self.assertIn('prefers-reduced-motion', shell_html)
        self.assertIn('Offline. Your work is kept and sent later', shell_html)
        self.assertIn('js/offline/banner', shell_html)
        with open(os.path.join(settings.BASE_DIR, 'static', 'js', 'offline', 'banner.js'), encoding='utf-8') as f:
            script = f.read()
        for text in ('Offline. Your work is kept and sent later', 'Sync failed, retry',
                     'FieldTrackDB.getPendingSyncItems', 'SyncEngine.processQueue'):
            self.assertIn(text, script)

    def test_android_webview_ua_detect_and_bridge_js_present(self):
        webview_env_path = os.path.join(settings.BASE_DIR, 'static', 'js', 'webview_env.js')
        poller_path = os.path.join(settings.BASE_DIR, 'static', 'js', 'notification_poller.js')
        with open(webview_env_path, 'r', encoding='utf-8') as f:
            webview_env_js = f.read()
        with open(poller_path, 'r', encoding='utf-8') as f:
            poller_js = f.read()

        self.assertIn('SigntechApp', webview_env_js)
        self.assertIn('android_webview', webview_env_js)
        self.assertIn('SigntechApp', poller_js)
        self.assertIn('AndroidApp.showNotification', poller_js)

    def test_native_webview_app_config_and_manifest_intact(self):
        gradle_path = os.path.join(settings.BASE_DIR, 'app', 'build.gradle')
        manifest_path = os.path.join(settings.BASE_DIR, 'app', 'src', 'main', 'AndroidManifest.xml')
        offline_path = os.path.join(settings.BASE_DIR, 'app', 'src', 'main', 'assets', 'offline.html')

        with open(gradle_path, 'r', encoding='utf-8') as f:
            gradle_text = f.read()
        with open(manifest_path, 'r', encoding='utf-8') as f:
            android_manifest = f.read()

        self.assertIn('applicationId "bd.com.athome.attendence.twa"', gradle_text)
        self.assertIn('versionCode 7', gradle_text)
        self.assertIn('versionName "2.2.0"', gradle_text)
        self.assertNotIn('findProperty', gradle_text)  # the signing key comes from the environment only
        self.assertNotIn('androidbrowserhelper', gradle_text)
        self.assertIn('androidx.webkit:webkit', gradle_text)
        self.assertIn('androidx.swiperefreshlayout:swiperefreshlayout', gradle_text)
        self.assertIn('androidx.core:core-splashscreen', gradle_text)

        self.assertIn('android:name=".MainActivity"', android_manifest)
        self.assertIn('android:allowBackup="false"', android_manifest)
        self.assertNotIn('LauncherActivity', android_manifest)
        self.assertNotIn('DelegationService', android_manifest)
        self.assertTrue(os.path.exists(offline_path))
