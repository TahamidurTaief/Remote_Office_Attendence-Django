"""Keep credentials and phone numbers out of log output."""
import logging
import re

_SECRET = re.compile(
    r"""(?ix)(\b[\w-]*(?:password|passwd|secret|token|api[_-]?key|authorization|signature)[\w-]*["']?\s*[:=]\s*["']?)
        ((?:bearer\s+|basic\s+)?[^\s"',;&}]+)"""
)
_URL_CREDENTIALS = re.compile(r'(\b[a-z][a-z0-9+.-]*://[^:/\s@]+:)[^@\s]+(@)', re.I)
_PHONE = re.compile(r'(?<!\d)((?:\+?88)?01[3-9]\d{2})\d{4}(\d{2})(?!\d)')


def redact(text: str) -> str:
    text = _URL_CREDENTIALS.sub(r'\1[redacted]\2', text)
    text = _SECRET.sub(r'\1[redacted]', text)
    return _PHONE.sub(r'\1****\2', text)


class RedactSensitiveFilter(logging.Filter):
    def filter(self, record):
        try:
            message = record.getMessage()
        except Exception:
            return True
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        return True
