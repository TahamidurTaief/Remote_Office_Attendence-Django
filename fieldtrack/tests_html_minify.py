from django.test import SimpleTestCase

from fieldtrack.html_minify import strip_indentation


class StripIndentationTests(SimpleTestCase):
    def test_indentation_goes_and_words_stay_apart(self):
        self.assertEqual(strip_indentation(b'<p>\n      one\n\n   two</p>'), b'<p>\none\n\ntwo</p>')

    def test_text_the_user_typed_is_untouched(self):
        for html in (b'<textarea>\n  a\n\n    b</textarea>', b'<pre>\n  x\n    y</pre>',
                     b'<script>const t = `\n   x`;</script>', b'<TEXTAREA rows="2">\n   a</TEXTAREA>'):
            self.assertEqual(strip_indentation(b'<div>\n  ' + html + b'\n  </div>'), b'<div>\n' + html + b'\n</div>')

    def test_bangla_survives(self):
        text = '<p>\n   \u09b8\u09be\u0987\u09a8\u099f\u09c7\u0995</p>'
        self.assertEqual(strip_indentation(text.encode()).decode(), text.replace('   ', ''))
