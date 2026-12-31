"""Simple line icons for the back office: {% icon "box" %}. One stroke style in the text
colour, so they look the same on every device (emoji differ per phone and are colourful)."""
from functools import cache
from pathlib import Path

from django import template
from django.conf import settings
from django.utils.html import format_html
from django.utils.safestring import mark_safe

register = template.Library()

# 24×24 outlines, drawn with currentColor strokes.
ICONS = {
    "plus": "M12 5v14M5 12h14",
    "check": "M5 12.5l4.5 4.5L19 7",
    "upload": "M12 16V4M7 9l5-5 5 5M4 20h16",
    "download": "M12 4v12M7 11l5 5 5-5M4 20h16",
    "user": "M12 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM4 21c0-4.4 3.6-8 8-8s8 3.6 8 8",
    "copy": "M9 9h11v11H9zM5 15H4V4h11v1",
    "bar-chart": "M4 20V11M10 20V5M16 20v-7M22 20H2",
    "book": "M4 5a2 2 0 0 1 2-2h13v15H6a2 2 0 0 0-2 2zM4 20a2 2 0 0 0 2 1h13v-3",
    "percent": "M19 5 5 19M7.5 9.5a2 2 0 1 0 0-4 2 2 0 0 0 0 4zM16.5 18.5a2 2 0 1 0 0-4 2 2 0 0 0 0 4z",
    "file": "M6 3h8l4 4v14H6zM14 3v4h4M9 13h6M9 17h6",
    "layers": "M12 3 2 8l10 5 10-5zM2 13l10 5 10-5",
    "handshake": "M11 17l2 2a1 1 0 1 0 3-3M14 14l2.5 2.5a1 1 0 1 0 3-3l-3.88-3.88a3 3 0 0 0-4.24 0l-.88.88a1 1 0 1 1-3-3l2.81-2.81a5.79 5.79 0 0 1 7.06-.87l.47.28a2 2 0 0 0 1.42.25L21 4M21 3l1 11h-2M3 3 2 14l6.5 6.5a1 1 0 1 0 3-3M3 4h8",
    "megaphone": "M3 10v4h4l8 5V5L7 10zM18 9a3 3 0 0 1 0 6",
    "menu": "M4 6h16M4 12h16M4 18h16",
    "chevron": "M9 6l6 6-6 6",
    "caret": "M6 9l6 6 6-6",
    "back": "M15 6l-6 6 6 6",
    "logout": "M15 4h4v16h-4M10 8l-4 4 4 4M6 12h11",
    "external": "M14 4h6v6M20 4l-9 9M18 14v6H4V6h6",
    "home": "M3 11 12 4l9 7M5 10v10h14V10",
    "receipt": "M6 3h12v18l-3-2-3 2-3-2-3 2zM9 8h6M9 12h6",
    "clipboard": "M8 4H6v17h12V4h-2M9 3h6v3H9zM9 12h6M9 16h4",
    "box": "M3 7l9-4 9 4-9 4-9-4zM3 7v10l9 4 9-4V7M12 11v10",
    "users": "M9 11.5a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7zM3 20c0-3.3 2.7-6 6-6s6 2.7 6 6"
        "M16 4.6a3.5 3.5 0 0 1 0 6.8M18 14.3c1.8.8 3 2.9 3 5.7",
    "tag": "M3 12V4h8l10 10-8 8zM7.5 9.5a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3z",
    "layout": "M3 4h18v16H3zM3 9h18M9 9v11",
    "link": "M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3"
        "a4 4 0 0 0 5.7 5.7l1-1",
    "wallet": "M3 6h18v14H3zM3 10h18M16 15h2",
    "sliders": "M4 7h9M17 7h3M4 17h3M11 17h9M15 9a2 2 0 1 0 0-4 2 2 0 0 0 0 4z"
        "M9 19a2 2 0 1 0 0-4 2 2 0 0 0 0 4z",
    "filter": "M3 5h18l-7 8.5V19l-4 2v-7.5z",
    "columns": "M4 4h16v16H4zM9.3 4v16M14.7 4v16",
    "close": "M6 6l12 12M18 6L6 18",
    "info": "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 11v5M12 8h.01",
    "whatsapp": "M21 11.5a8.4 8.4 0 0 1-12.2 7.5L3 21l2-5.6A8.4 8.4 0 1 1 21 11.5z"
        "M9.2 8.2c-.9 2.9 3.5 7.3 6.3 6.3l.5-1.7-2-1.1-.9.8a4.5 4.5 0 0 1-1.8-1.8l.8-.9-1.1-2z",
    "gift": "M3 8h18v4H3zM5 12v8h14v-8M12 8v12M12 8c-1.5-4-6-3.5-5 0M12 8c1.5-4 6-3.5 5 0",
    "alert": "M12 3 2 20h20zM12 10v4M12 17h.01",
    "bell": "M6 16V10a6 6 0 0 1 12 0v6l2 2H4zM10 21h4",
    "lock": "M5 11h14v10H5zM8 11V7a4 4 0 0 1 8 0v4",
    "help": "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM9.6 9.2a2.5 2.5 0 0 1 4.8.9c0 1.7-2.4 2.2-2.4 3.6M12 17h.01",
    "message": "M21 11.5a8.4 8.4 0 0 1-12.2 7.5L3 21l2-5.6A8.4 8.4 0 1 1 21 11.5z",
    "eye": "M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z",
    "check-circle": "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM8 12l3 3 5-6",
    "cash": "M3 6h18v12H3zM12 14.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zM6.5 9v6M17.5 9v6",
    "trend-down": "M3 7l6 6 4-4 8 8M15 17h6v-6",
    "cart": "M3 4h2l2.5 11h10l2-8H6.5M9 21a1.3 1.3 0 1 0 0-2.6A1.3 1.3 0 0 0 9 21z"
        "M17 21a1.3 1.3 0 1 0 0-2.6 1.3 1.3 0 0 0 0 2.6z",
    "printer": "M7 9V3h10v6M3 9h18v8H3zM7 14h10v7H7z",
    "clock": "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7v5l3 2",
    "pin": "M12 21s-7-6.5-7-12a7 7 0 0 1 14 0c0 5.5-7 12-7 12zM12 11.5a2.5 2.5 0 1 0 0-5"
        " 2.5 2.5 0 0 0 0 5z",
    "locate": "M12 19a7 7 0 1 0 0-14 7 7 0 0 0 0 14zM12 2v4M12 18v4M2 12h4M18 12h4",
    "search": "M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14zM20 20l-4-4",
    "note": "M4 4h12l4 4v12H4zM8 12h8M8 16h5",
    "calendar": "M3 5h18v16H3zM3 10h18M8 3v4M16 3v4",
    "store": "M4 10v10h16V10M3 4h18l-1 6H4zM10 20v-5h4v5",
    "bag": "M5 8h14l1 13H4zM8.5 11V7a3.5 3.5 0 0 1 7 0v4",
    "truck": "M3 6h11v10H3zM14 9h4l3 3v4h-7M7 19.8a1.8 1.8 0 1 0 0-3.6 1.8 1.8 0 0 0 0 3.6z"
        "M17 19.8a1.8 1.8 0 1 0 0-3.6 1.8 1.8 0 0 0 0 3.6z",
    "plug": "M9 3v5M15 3v5M7 8h10v3a5 5 0 0 1-10 0zM12 16v5",
    "star": "M12 3l2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1-4.4-4.3 6.1-.9z",
    "bank": "M3 10l9-6 9 6M5 10v8M9.5 10v8M14.5 10v8M19 10v8M3 20h18",
    "arrow-in": "M12 4v12M7 11l5 5 5-5M5 20h14",
    "arrow-out": "M12 20V8M7 13l5-5 5 5M5 4h14",
    "swap": "M4 8h14l-4-4M20 16H6l4 4",
    "link-check": "M5 12.5l4.5 4.5L19 7M3 21h18",
    "building": "M4 21V4h11v17M15 9h5v12M8 8h3M8 12h3M8 16h3M3 21h18",
    "pie": "M12 3v9h9a9 9 0 1 1-9-9zM15 3.5A9 9 0 0 1 20.5 9H15z",
    "list": "M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01",
    "undo": "M9 14L4 9l5-5M4 9h11a5 5 0 0 1 0 10h-3",
    "command": "M9 6a3 3 0 1 0-3 3h12a3 3 0 1 0-3-3v12a3 3 0 1 0 3-3H6a3 3 0 1 0 3 3z",
}


@register.simple_tag
def icon(name, label=""):
    path = ICONS.get(name)
    if path is None:
        return ""
    aria = format_html(' role="img" aria-label="{}"', label) if label else mark_safe(
        ' aria-hidden="true"')
    return format_html('<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"{}><path d="{}"/></svg>',
        aria, path)


@cache
def _drawing(name):
    """static/img/art/<name>.svg, written into the page so its stamp can move and the cash register has it offline."""
    svg = (Path(settings.BASE_DIR) / "static" / "img" / "art" / f"{name}.svg").read_text().strip()
    return mark_safe(svg.replace("<svg ", '<svg class="art" aria-hidden="true" focusable="false" ', 1))


@register.simple_tag
def art(name):
    """{% art "calm" %}: one of the drawings of the success set (docs/notes/ui.md, "Drawings")."""
    return _drawing(name)


@register.simple_tag
def success_art(message):
    """Which drawing goes with a success message, and whether it is a moment (a banner) or a passing note."""
    from apps.shops.success_art import pick
    return pick(message)


@register.simple_tag
def mark(name):
    """{% mark "paid" %}: a status mark alone; the shapes are in merchant-shell.css ("Status marks")."""
    return format_html('<i class="st-mark st-mark-{}" aria-hidden="true"></i>', name)


STAMPS = {"paid": "LUNAS", "open": "BELUM DIBAYAR", "partial": "DIBAYAR SEBAGIAN", "overdue": "LEWAT JATUH TEMPO",
          "void": "DIBATALKAN", "returned": "DIRETUR", "swapped": "DITUKAR"}


@register.simple_tag
def stamp(kind):
    """{% stamp "paid" %}: the ink stamp of a document's status. What still has to be paid has a broken frame:
    only a finished document looks stamped for good. The ink is uneven like a real pad (one SVG filter)."""
    word = STAMPS.get(kind)
    if not word:
        return ""
    text = len(word) * 16
    width = text + 40
    dash = mark_safe(' stroke-dasharray="9 6"') if kind in ("open", "partial", "overdue") else ""
    inner = "" if dash else format_html(
        '<rect x="8" y="10" width="{}" height="38" rx="4" fill="none" stroke="currentColor" stroke-width="1.2"/>', width - 8)
    return format_html('<svg class="stamp-ink is-{}" viewBox="0 0 {} 66" role="img" aria-label="{}">'
        '<filter id="ink-{}" x="-5%" y="-10%" width="110%" height="120%"><feTurbulence type="fractalNoise" baseFrequency=".55" '
        'numOctaves="2" seed="7" result="n"/><feDisplacementMap in="SourceGraphic" in2="n" scale="1.6" result="d"/>'
        '<feColorMatrix in="n" values="0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 -5 4.3" result="m"/>'
        '<feComposite in="d" in2="m" operator="in"/></filter>'
        '<g filter="url(#ink-{})"><g transform="rotate(-3 {} 33)"><rect x="4" y="6" width="{}" height="46" rx="7" fill="none" '
        'stroke="currentColor" stroke-width="2.6"{}/>{}<text x="{}" y="36.5" text-anchor="middle" textLength="{}" fill="currentColor">{}'
        '</text></g></g></svg>', kind, width + 8, word.capitalize(), kind, kind, width // 2, width, dash, inner,
        width // 2 + 4, text, word)
