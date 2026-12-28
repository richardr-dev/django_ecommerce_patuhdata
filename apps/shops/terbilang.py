"""An amount in Indonesian words, as printed on paper invoices ("Terbilang"): 1250000 → "Satu juta dua ratus lima
puluh ribu rupiah". Pure text: no models, no settings."""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

UNITS = ("", "satu", "dua", "tiga", "empat", "lima", "enam", "tujuh", "delapan", "sembilan", "sepuluh", "sebelas")
SCALES = ((10 ** 12, "triliun"), (10 ** 9, "miliar"), (10 ** 6, "juta"), (10 ** 3, "ribu"))
LIMIT = 10 ** 15


def words(number):
    """The words of a whole number from 0 up to 999 triliun."""
    if number == 0:
        return "nol"
    parts = []
    for size, name in SCALES:
        count, number = divmod(number, size)
        if count == 1 and size == 1000:
            parts.append("seribu")
        elif count:
            parts.append(f"{_hundreds(count)} {name}")
    if number:
        parts.append(_hundreds(number))
    return " ".join(parts)


def _hundreds(number):
    count, rest = divmod(number, 100)
    parts = ["seratus" if count == 1 else f"{UNITS[count]} ratus"] if count else []
    if rest >= 20:
        parts.append(f"{UNITS[rest // 10]} puluh")
        rest %= 10
    elif rest >= 12:
        parts.append(f"{UNITS[rest - 10]} belas")
        rest = 0
    if rest:
        parts.append(UNITS[rest])
    return " ".join(parts)


def rupiah(value):
    """The amount rounded to whole rupiah, the way ``|rp`` prints it, so the words never differ from the figure.
    Empty for something that is not a number or is too large to write out."""
    try:
        number = Decimal(str(value)).quantize(Decimal(1), ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return ""
    if not number.is_finite() or abs(number) >= LIMIT:
        return ""
    text = words(abs(int(number))) + " rupiah"
    return ("minus " + text if number < 0 else text).capitalize()
