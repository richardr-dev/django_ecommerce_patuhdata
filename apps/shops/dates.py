"""Dates in Indonesian text (messages, warnings, labels) whatever locale is active: "06 Des 2026", "06 Des 2026 14:05".

Use it instead of ``%b`` / ``%B`` in f-strings: strftime prints English month names ("Dec"), and a worker or a
WhatsApp message has no request locale to fall back on."""
from datetime import datetime

from django.utils import timezone
from django.utils.dateparse import parse_date as _django_parse_date

SHORT = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")
LONG = ("Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus", "September", "Oktober",
    "November", "Desember")


def parse_date(value):
    """Django's ``parse_date`` that reads an impossible day as unreadable.

    Django raises ValueError for text of the right shape that is no day (2026-13-45, 2026-02-30), so a typed or
    bookmarked ``?start=2026-13-45`` was an error page. Here it is None, like any other text that is not a date."""
    if not isinstance(value, str):
        return value if hasattr(value, "isoformat") and not isinstance(value, datetime) else None
    try:
        day = _django_parse_date(value.strip())
    except ValueError:
        return None
    # A date box sends 0002-01-01 while its year is being typed; counting back from it is an OverflowError.
    return day if day and 1900 <= day.year <= 2100 else None


def local_day(moment):
    """The day a stored moment falls on in Jakarta. A datetime read from the database is UTC, so its own ``.date()``
    is the day before for anything done between 00:00 and 07:00."""
    return timezone.localtime(moment).date() if timezone.is_aware(moment) else moment.date()


def tgl(value, *, time=False, year=True, long=False):
    """``06 Des 2026``; ``time=True`` adds the local hour (aware datetimes are turned to local time first)."""
    if value is None:
        return ""
    if isinstance(value, datetime) and timezone.is_aware(value):
        value = timezone.localtime(value)
    month = (LONG if long else SHORT)[value.month - 1]
    text = f"{value.day:02d} {month}" + (f" {value.year}" if year else "")
    if time and isinstance(value, datetime):
        text += f" {value:%H:%M}"
    return text
