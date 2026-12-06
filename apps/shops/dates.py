"""Dates in Indonesian text (messages, warnings, labels) whatever locale is active: "06 Des 2026", "06 Des 2026 14:05".

Use it instead of ``%b`` / ``%B`` in f-strings: strftime prints English month names ("Dec"), and a worker or a
WhatsApp message has no request locale to fall back on."""
from datetime import datetime

from django.utils import timezone

SHORT = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")
LONG = ("Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus", "September", "Oktober",
    "November", "Desember")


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
