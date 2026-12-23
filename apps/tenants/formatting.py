"""One place for money formatting: ``৳ 12,45,000`` (lakh/crore grouping)."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CURRENCY_SYMBOLS = {'BDT': '৳', 'USD': '$', 'EUR': '€', 'GBP': '£', 'INR': '₹'}
CENT = Decimal('0.01')


def to_decimal(value):
    if value is None or value == '' or isinstance(value, bool):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def group_digits(digits: str, style: str = 'lakh') -> str:
    if style == 'none' or len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    size = 3 if style == 'thousand' else 2
    parts = []
    while head:
        parts.insert(0, head[-size:])
        head = head[:-size]
    return ','.join(parts + [tail])


def format_amount(value, *, grouping='lakh', decimals=None) -> str:
    """Grouped number. ``decimals=None`` hides paisa when they are zero."""
    number = to_decimal(value)
    if number is None:
        return ''
    number = number.quantize(CENT, rounding=ROUND_HALF_UP)
    if decimals is None:
        decimals = 0 if number == number.to_integral_value() else 2
    if decimals != 2:
        number = number.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    sign = '-' if number < 0 else ''
    whole, _, fraction = format(abs(number), 'f').partition('.')
    return f"{sign}{group_digits(whole, grouping)}{'.' + fraction if fraction else ''}"


def format_money(value, *, currency='BDT', symbol=None, grouping='lakh', decimals=None) -> str:
    amount = format_amount(value, grouping=grouping, decimals=decimals)
    if not amount:
        return ''
    symbol = symbol or CURRENCY_SYMBOLS.get(currency, currency)
    return f'-{symbol} {amount[1:]}' if amount.startswith('-') else f'{symbol} {amount}'
