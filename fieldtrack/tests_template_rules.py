"""Mistakes django-cotton accepts silently."""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

TAG = re.compile(r'<c-([\w.-]+)\b((?:[^>"\']|"[^"]*"|\'[^\']*\')*)>')


class TemplateRulesTests(SimpleTestCase):
    def components(self):
        for path in Path(settings.BASE_DIR, 'templates').rglob('*.html'):
            for match in TAG.finditer(path.read_text(encoding='utf-8')):
                yield path.relative_to(settings.BASE_DIR), match

    def test_dynamic_attributes_use_no_filters(self):
        """``:value="x|default:''"`` renders as empty; write ``value="{{ x|default:'' }}"``."""
        bad = [f'{path}: {match.group(1)} {attribute}' for path, match in self.components()
               for attribute in re.findall(r'\s(:[\w-]+="[^"{|]*[^"{|\s]\|[^"|][^"]*")', match.group(2))]
        self.assertEqual(bad, [])

    def test_no_self_closing_components(self):
        bad = [f'{path}: c-{match.group(1)}' for path, match in self.components()
               if match.group(1) != 'vars' and match.group(2).rstrip().endswith('/')]
        self.assertEqual(bad, [])

    def test_a_question_before_a_deletion_names_what_goes(self):
        whole = ('Empty the whole trash', 'Change the backup key')  # these are about everything there is
        bad = [f'{path.name}: {text}' for path in Path(settings.BASE_DIR, 'templates').rglob('*.html')
               for text in re.findall(r'(?:data|hx)-confirm="([^"]+)"', path.read_text(encoding='utf-8')) if '{{' not in text and not text.startswith(whole)]
        self.assertEqual(bad, [])

    def test_no_dialog_of_the_browser(self):
        """confirm(), alert() and prompt() stop the page and do not exist in the Android app's web view without extra code."""
        files = [*Path(settings.BASE_DIR, 'templates').rglob('*.html'), *Path(settings.BASE_DIR, 'static/js').glob('*.js')]
        bad = [f'{path.name}: {found.group(0)}' for path in files
               for found in re.finditer(r'(?:window\.|[;{(=\s"])(?:confirm|alert|prompt)\(\s*[\'"`]', path.read_text(encoding='utf-8'))]
        self.assertEqual(bad, [])
