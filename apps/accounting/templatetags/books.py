"""Amounts in the books: {{ value|rp }} prints Rp1.250.000 or −Rp1.250.000 in the company's book currency
(apps/shops/currency.py; $1,250.00 once USD is switched on), {{ value|abs }}."""
from decimal import Decimal, InvalidOperation

from django import template

from apps.shops import currency, terbilang

register = template.Library()


def _number(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


@register.filter(name="abs")
def absolute(value):
    number = _number(value)
    return abs(number) if number is not None else value


@register.filter
def rp(value, blank_zero=""):
    """Rupiah with a real minus sign; ``|rp:"-"`` prints an en dash for zero."""
    number = _number(value)
    if number is None:
        return ""
    if not number and blank_zero:
        return "–"
    return currency.current().format(number)


@register.filter(name="terbilang")
def in_words(value):
    """The amount in words under an invoice total; empty when the books are not in rupiah."""
    return terbilang.rupiah(value) if currency.current().code == "IDR" else ""


@register.filter
def signed_rp(value):
    """+Rp150.000 for money in, −Rp10.000 for money out."""
    number = _number(value)
    if number is None:
        return ""
    return currency.current().format(number, signed=True)


@register.filter
def get(container, key):
    """{{ mapping|get:key }} for dictionaries whose key is a variable."""
    try:
        return container[key]
    except (KeyError, TypeError, IndexError):
        return ""


@register.filter
def index(sequence, position):
    """{{ list|index:forloop.counter0 }}: the item at a position, else empty."""
    try:
        return sequence[int(position)]
    except (IndexError, TypeError, ValueError, KeyError):
        return ""


@register.filter
def add_money(value, other):
    """Decimal sum for amounts (Django's ``add`` turns Decimals into int or '')."""
    a, b = _number(value), _number(other)
    return (a or Decimal(0)) + (b or Decimal(0))


@register.filter
def sub(value, other):
    a, b = _number(value), _number(other)
    return (a or Decimal(0)) - (b or Decimal(0))


@register.filter
def split(value, sep=" "):
    return str(value).split(sep)


@register.filter
def amt(value):
    """A statement figure the listed-company way: no currency symbol on the line (the heading says
    "Dinyatakan dalam Rupiah"), thousands separated, a negative in parentheses, zero as a dash."""
    number = _number(value)
    if number is None:
        return ""
    cur = currency.current()
    shown = cur.format(abs(number)).replace(cur.symbol, "", 1)
    if shown.strip("0.,") == "":
        return "-"
    return f"({shown})" if number < 0 else shown


@register.simple_tag
def currency_name():
    """"Rupiah" for the heading line "(Dinyatakan dalam Rupiah)"."""
    return currency.current().label.split(" (")[0]


@register.filter
def person(user):
    """The name a colleague knows, not the address they sign in with; the sign-in name only when no name is filled in."""
    return "" if not user else (user.get_full_name() or user.username)
