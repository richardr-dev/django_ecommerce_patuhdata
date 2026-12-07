"""What each status in an imported file becomes, chosen by the person importing.

A marketplace export or a sales sheet carries the marketplace's own status words ("Dibatalkan", "Pengembalian
Dana", "Selesai", "Batal oleh pembeli"...). The import guesses a category from the words; the import pages list
every status found in the file with that guess, and the person may choose another one. The choice is kept per
person and company (``ImportPreference.status_map``, per import kind) and applied to the next file too."""
from collections import Counter

from .adapters import normalize_state
from .models import ImportPreference

SKIP = "skip"

# Marketplace order files: the order states the import knows, plus "leave it out".
MARKETPLACE = [
    ("completed", "Selesai (penjualan)"),
    ("shipped", "Sedang dikirim"),
    ("active", "Diproses / dikemas"),
    ("cancelled", "Dibatalkan"),
    ("returned", "Retur / dikembalikan"),
    (SKIP, "Lewati (jangan diimpor)"),
]
# The sales sheet (Buat banyak invoice): a sale, a sale that came back, or not a sale at all.
SALE, RETURN = "sale", "return"
SHEET = [
    (SALE, "Penjualan"),
    (RETURN, "Retur (invoice + nota kredit)"),
    (SKIP, "Dibatalkan / lewati"),
]
SHEET_KIND = "sheet"
RETURN_WORDS = ("retur", "return", "dikembalikan", "pengembalian", "refund")
SALE_WORDS = {"", "sales", "sale", "penjualan", "selesai", "lunas", "terjual", "completed", "berhasil"}
SALE_LETTERS = [sorted(word) for word in SALE_WORDS if len(word) >= 4]


def key(text):
    return " ".join((text or "").lower().split())


def marketplace_guess(text):
    return normalize_state(text) if key(text) else "completed"


def sheet_guess(text):
    word = key(text)
    if any(part in word for part in RETURN_WORDS):
        return RETURN
    if word in SALE_WORDS or sorted(word) in SALE_LETTERS:      # "Slaes": the letters of "sales" typed out of order
        return SALE
    return SKIP


def choices_for(kind):
    return SHEET if kind == SHEET_KIND else MARKETPLACE


def guess(kind, text):
    return sheet_guess(text) if kind == SHEET_KIND else marketplace_guess(text)


def saved(user, store, kind):
    pref = ImportPreference.objects.filter(user=user, store=store).first()
    return dict((pref.status_map or {}).get(kind) or {}) if pref else {}


def remember(user, store, kind, mapping):
    """Keep the person's choices for this kind of import (merged with the earlier ones)."""
    if not mapping:
        return
    from .import_prefs import get
    pref = get(user, store)
    data = dict(pref.status_map or {})
    data[kind] = {**(data.get(kind) or {}), **mapping}
    data["_v"] = 2
    pref.status_map = data
    pref.save()


def from_post(post, kind):
    """``{status key: category}`` from the status table's fields ``status_key`` / ``status_cat`` (pairs)."""
    allowed = {code for code, _ in choices_for(kind)}
    return {key(text): cat for text, cat in zip(post.getlist("status_key"), post.getlist("status_cat"), strict=False)
            if cat in allowed}


def resolve(kind, text, mapping):
    return mapping.get(key(text)) or guess(kind, text)


def table(kind, texts, mapping):
    """Rows for the status table: ``[{text, key, count, chosen, guessed, changed}]``, most frequent first."""
    counts = Counter(key(t) for t in texts)
    shown = {}
    for text in texts:
        shown.setdefault(key(text), (text or "").strip())
    rows = []
    for k, count in counts.most_common():
        guessed = guess(kind, k)
        chosen = mapping.get(k) or guessed
        rows.append({"text": shown[k] or "(tanpa status)", "key": k, "count": count, "chosen": chosen,
                     "guessed": guessed, "changed": chosen != guessed})
    return rows
