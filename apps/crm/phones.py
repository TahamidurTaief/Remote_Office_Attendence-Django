"""One stored form for every phone number, so searching and duplicate checks never depend on how it was typed."""
import re

_BANGLA_DIGITS = str.maketrans('\u09e6\u09e7\u09e8\u09e9\u09ea\u09eb\u09ec\u09ed\u09ee\u09ef', '0123456789')


def normalize_phone(raw) -> str:
    """``01712-345678``, ``8801712345678`` and ``+880 1712 345678`` all become ``+8801712345678``.

    Other countries need a leading ``+`` or ``00``. Returns '' when it cannot be a phone number.
    """
    text = str(raw or '').translate(_BANGLA_DIGITS).strip()
    international = text.startswith(('+', '00'))
    digits = re.sub(r'\D', '', text)
    if text.startswith('00'):
        digits = digits[2:]
    if digits.startswith('8800'):  # +880 (0)17...
        digits = '880' + digits[4:]
    if digits.startswith('880') and 11 <= len(digits) <= 13:
        return '+' + digits
    if international:
        return '+' + digits if 8 <= len(digits) <= 15 else ''
    if digits.startswith('0') and 9 <= len(digits) <= 11:
        return '+880' + digits[1:]
    if digits.startswith('1') and len(digits) == 10:
        return '+880' + digits
    return ''


def phone_search_digits(raw) -> str:
    """The part of a typed number that every stored form contains. Empty when it is not number-like."""
    text = str(raw or '').translate(_BANGLA_DIGITS)
    if re.search(r'[^\d+\-\s().]', text):
        return ''
    digits = re.sub(r'\D', '', text)
    if digits.startswith('00'):
        digits = digits[2:]
    if digits.startswith('880'):
        digits = digits[3:]
    digits = digits.lstrip('0')
    return digits if len(digits) >= 4 else ''


def display_phone(value) -> str:
    """``+8801712345678`` -> ``01712-345678``; foreign numbers stay as they are."""
    if value and value.startswith('+8801') and len(value) == 14:
        return f'0{value[4:8]}-{value[8:]}'
    return value or ''
