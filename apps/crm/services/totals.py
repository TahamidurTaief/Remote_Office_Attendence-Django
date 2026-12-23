"""All quotation arithmetic. Nothing else in the project may add up a quotation."""
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal('0.01')
HUNDRED = Decimal('100')


def money(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class LineTotal:
    gross: Decimal
    net: Decimal
    tax: Decimal

    @property
    def total(self):
        return self.net + self.tax

    @property
    def discount_percent(self):
        return (self.gross - self.net) * HUNDRED / self.gross if self.gross else Decimal('0')


@dataclass(frozen=True)
class QuoteTotal:
    lines: tuple
    subtotal: Decimal
    discount: Decimal
    tax: Decimal
    grand: Decimal


def line_total(quantity, unit_price, discount_percent=0, tax_percent=0, extra_discount=0):
    """quantity x price, minus the line discount, minus the quotation discount, then tax. Every amount has two decimals."""
    quantity, unit_price = Decimal(quantity), Decimal(unit_price)
    if quantity <= 0:
        raise ValueError('Quantity must be more than zero.')
    if unit_price < 0:
        raise ValueError('Price cannot be negative.')
    for percent in (discount_percent, tax_percent, extra_discount):
        if not 0 <= Decimal(percent) <= HUNDRED:
            raise ValueError('Percentages go from 0 to 100.')
    gross = money(quantity * unit_price)
    net = money(gross * (1 - Decimal(discount_percent) / HUNDRED) * (1 - Decimal(extra_discount) / HUNDRED))
    return LineTotal(gross=gross, net=net, tax=money(net * Decimal(tax_percent) / HUNDRED))


def quote_total(lines, extra_discount=0):
    """``lines``: dicts with quantity, unit_price, discount_percent, tax_percent. Sums the rounded lines, so the
    printed column always adds up to the printed total."""
    totals = tuple(line_total(line['quantity'], line['unit_price'], line.get('discount_percent') or 0,
                              line.get('tax_percent') or 0, extra_discount or 0) for line in lines)
    zero = Decimal('0.00')
    gross, net = sum((row.gross for row in totals), zero), sum((row.net for row in totals), zero)
    tax = sum((row.tax for row in totals), zero)
    return QuoteTotal(lines=totals, subtotal=gross, discount=gross - net, tax=tax, grand=net + tax)


_ONES = ('', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten', 'eleven', 'twelve', 'thirteen',
         'fourteen', 'fifteen', 'sixteen', 'seventeen', 'eighteen', 'nineteen')
_TENS = ('', '', 'twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety')


def _words(number):
    if number < 20:
        return _ONES[number]
    if number < 100:
        return f'{_TENS[number // 10]} {_ONES[number % 10]}'.strip()
    for size, name in ((10_000_000, 'crore'), (100_000, 'lakh'), (1_000, 'thousand'), (100, 'hundred')):
        if number >= size:
            return f'{_words(number // size)} {name} {_words(number % size)}'.strip()


def amount_in_words(value, currency='BDT'):
    """1245000.50 -> "Taka twelve lakh forty five thousand and fifty paisa only"."""
    name, part = {'BDT': ('Taka', 'paisa'), 'USD': ('US dollar', 'cents'), 'EUR': ('Euro', 'cents')}.get(currency, (currency, 'cents'))
    value = money(value)
    whole, fraction = int(value), int((value % 1) * 100)
    text = f"{name} {_words(whole) or 'zero'}"
    return f'{text} and {_words(fraction)} {part} only' if fraction else f'{text} only'
