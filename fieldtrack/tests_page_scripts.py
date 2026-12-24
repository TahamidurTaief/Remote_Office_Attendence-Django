"""Rules for scripts in templates, explained in static/js/page.js. Pages are swapped in, so a script must not count on a page load."""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

ROOT = Path(settings.BASE_DIR, 'templates')
SCRIPT = re.compile(r'<script\b([^>]*)>(.*?)</script>', re.S)
SHELL = 'cotton/app-shell.html'


def parts():
    """Templates that end up inside #ft-main-content: everything but the shell and pages with their own <html>."""
    for path in ROOT.rglob('*.html'):
        name, text = path.relative_to(ROOT).as_posix(), path.read_text(encoding='utf-8')
        if name == SHELL or '<!doctype' in text[:400].lower() or name.startswith('accounts/emails/') or 'pdf' in name:
            continue
        yield name, text


class PageScriptTests(SimpleTestCase):
    def scripts(self):
        for name, text in parts():
            for attributes, code in SCRIPT.findall(text):
                if 'src=' not in attributes and 'json' not in attributes:
                    yield name, attributes, code

    def test_every_inline_script_uses_the_page_hook(self):
        self.assertEqual([name for name, attributes, _ in self.scripts() if 'data-ft-page' not in attributes], [])

    def test_every_script_is_closed(self):
        for name, text in parts():
            self.assertEqual(len(re.findall(r'<script\b', text)), text.count('</script>'), name)

    def test_none_waits_for_a_page_load_or_leaves_listeners_behind(self):
        wrong = re.compile(r"DOMContentLoaded|(?<![\w.])(?:window|document|document\.body)\.addEventListener|(?<![\w.])setInterval\(")
        self.assertEqual([(name, wrong.search(code)[0]) for name, _, code in self.scripts() if wrong.search(code)], [])

    def test_they_can_run_twice(self):
        """let and const at the top level fail on the second visit."""
        for name, _, code in self.scripts():
            body = code.strip('\n')
            indent = re.match(r' *', body)[0]
            found = re.findall(rf'^{indent}(?:let|const|class)\s+\w+.*$', body, re.M)
            if body.lstrip().startswith(('(function', '(() =>', '(async')):
                continue
            self.assertEqual(found, [], name)

    def test_pages_move_through_the_navigation(self):
        wrong = re.compile(r"(?<![\w.])(?:window\.)?location\.(?:reload\(|assign\(|replace\(|href\s*=[^=])|\.form\.submit\(\)")
        self.assertEqual([(name, wrong.search(text)[0]) for name, text in parts() if wrong.search(text)], [])

    def test_components_leave_no_listener_or_timer_behind(self):
        """Alpine removes @event.window by itself; what init() adds by hand needs a destroy()."""
        for name, text in parts():
            code = SCRIPT.sub('', re.sub(r'\{% comment %\}.*?\{% endcomment %\}', '', text, flags=re.S))
            self.assertNotRegex(code, r'(?:window|document)\.addEventListener', name)
            self.assertLessEqual(len(re.findall(r'setInterval\(', code)), code.count('destroy()'), name)

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_alpine_components_declare_what_they_assign(self):
        done = subprocess.run([shutil.which('node'), str(Path(settings.BASE_DIR, 'scripts/check_alpine_state.js'))], capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_every_handler_is_javascript_and_uses_names_that_exist(self):
        done = subprocess.run([shutil.which('node'), str(Path(settings.BASE_DIR, 'scripts/check_handlers.js'))], capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_the_other_node_checks(self):
        """Run here, because ten of them had been failing for months without anybody noticing."""
        names = sorted(path.name for pattern in ('test_*.js', 'verify_*.js') for path in Path(settings.BASE_DIR, 'scripts').glob(pattern))
        self.assertGreaterEqual(len(names), 6)
        for name in names:
            if 'purge_media' in name and not (shutil.which('bash') and Path(settings.BASE_DIR, '.git').exists()):
                continue  # drives a shell script on a git checkout
            with self.subTest(script=name):
                done = subprocess.run([shutil.which('node'), str(Path(settings.BASE_DIR, 'scripts', name))], capture_output=True, text=True, encoding='utf-8')
                self.assertEqual(done.returncode, 0, done.stdout[-500:] + done.stderr[-1500:])

    def test_nothing_of_alpine_2_is_left(self):
        old = re.compile(r'\bx-spread\b|x-show\.transition|\.__x\b|@[\w-]+\.away\b|x-on:[\w-]+\.away\b|Alpine\.(?:clone|discoverComponents|deferLoadingAlpine|onComponentInitialized)\b|window\.deferLoadingAlpine')
        sources = [*parts(), *((path.name, path.read_text(encoding='utf-8')) for path in Path(settings.BASE_DIR, 'static/js').rglob('*.js'))]
        self.assertEqual([(name, old.search(text)[0]) for name, text in sources if old.search(text)], [])

    def test_values_in_html_built_by_scripts_are_escaped(self):
        """A reason for leave once ran as code in the browser of the manager who opened the report."""
        for name, text in parts():
            for html in re.findall(r'(?:innerHTML|outerHTML)\s*\+?=\s*`([^`]*)`', text):
                for value in re.findall(r'\$\{([^}]*)\}', html):
                    self.assertTrue(value.startswith('ftPage.text('), f'{name}: {value}')

    def test_every_list_with_pages_or_filters_swaps_only_its_results(self):
        texts = dict(parts())
        marked = ('data-ft-results', 'hx-target', 'hx_target')
        for name, text in texts.items():
            if '/partials/' in name.replace('\\', '/') or 'cotton' in name or not re.search(r'<c-pagination|<(?:form|c-filter-bar)\b[^>]*method="get"', text, re.I):
                continue
            text += ''.join(texts.get(part, '') for part in re.findall(r'''include ['"]([^'"]+)['"]''', text))  # the table may be a file of its own
            self.assertTrue(any(mark in text for mark in marked) or '_list_body' in name, name)

    def test_no_invented_records(self):
        for name, text in parts():
            self.assertNotRegex(text, r'(?i)mock rows|sync intelligence|no external api', name)

    def test_no_view_answers_with_a_script(self):
        for path in Path(settings.BASE_DIR, 'apps').rglob('*.py'):
            if 'test' not in path.name and 'tests' not in path.parts:
                self.assertNotRegex(path.read_text(encoding='utf-8'), r'''HttpResponse\(\s*f?['"]<script''', path.name)

    def test_the_shell_owns_what_must_exist_once(self):
        shell = (ROOT / SHELL).read_text(encoding='utf-8')
        for part in ('<c-command-palette', '<c-bottom-nav', 'id="ft-main-content"', 'id="modal-container"'):
            self.assertEqual(shell.count(part), 1, part)
            others = [name for name, text in parts() if part in text and not name.startswith('cotton/')]
            self.assertEqual(others, [], part)

    def test_files_are_not_included_by_shell_and_page(self):
        shell = set(re.findall(r"static '(js/[^']+|vendor/[^']+)'", (ROOT / SHELL).read_text(encoding='utf-8')))
        for name, text in parts():
            self.assertEqual(shell & {src for attributes, _ in SCRIPT.findall(text) for src in re.findall(r"static '([^']+)'", attributes)}, set(), name)

    def test_results_of_lists_can_be_found_again(self):
        for name, text in parts():
            for tag in re.findall(r'<\w[^>]*\sdata-ft-results[^>]*>', text):
                self.assertIn(' id="', tag, name)

    def test_nothing_of_a_page_is_stored_by_htmx(self):
        page = Path(settings.BASE_DIR, 'static/js/page.js').read_text(encoding='utf-8')
        for rule in ('historyEnabled = false', 'historyCacheSize = 0', 'selfRequestsOnly = true', 'allowScriptTags = false', 'allowEval = false'):
            self.assertIn(rule, page)
        for name, text in parts():
            self.assertNotRegex(text, r'hx-on[:=]|hx-vals=[\'"]js:', name)  # these need allowEval
