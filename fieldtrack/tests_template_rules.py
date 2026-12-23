"""Mistakes django-cotton accepts silently."""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

TAG = re.compile(r'<c-([\w.-]+)\b((?:[^>"\']|"[^"]*"|\'[^\']*\')*)>')


class TemplateRulesTests(SimpleTestCase):
    def tags(self):
        for path in Path(settings.BASE_DIR, 'templates').rglob('*.html'):
            for match in TAG.finditer(path.read_text(encoding='utf-8')):
                yield path.relative_to(settings.BASE_DIR), match

    def test_dynamic_attributes_use_no_filters(self):
        """``:value="x|default:''"`` renders as empty; write ``value="{{ x|default:'' }}"``."""
        bad = [f'{path}: {match.group(1)} {attribute}' for path, match in self.tags()
               for attribute in re.findall(r'\s(:[\w-]+="[^"{|]*[^"{|\s]\|[^"|][^"]*")', match.group(2))]
        self.assertEqual(bad, [])

    def test_no_self_closing_components(self):
        bad = [f'{path}: c-{match.group(1)}' for path, match in self.tags()
               if match.group(1) != 'vars' and match.group(2).rstrip().endswith('/')]
        self.assertEqual(bad, [])
