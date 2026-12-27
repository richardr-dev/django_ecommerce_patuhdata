"""Provinces and cities as buyers and marketplaces write them, brought to one spelling. Pure: no database.

A marketplace gives province and city apart; a typed invoice or an Excel sale has one address line. ``from_address``
reads that line only when a province's name is written in it: a city alone is not guessed into a province."""
import re

PROVINCES = ("Aceh", "Sumatera Utara", "Sumatera Barat", "Riau", "Kepulauan Riau", "Jambi", "Bengkulu", "Sumatera Selatan",
    "Kepulauan Bangka Belitung", "Lampung", "Banten", "DKI Jakarta", "Jawa Barat", "Jawa Tengah", "DI Yogyakarta",
    "Jawa Timur", "Bali", "Nusa Tenggara Barat", "Nusa Tenggara Timur", "Kalimantan Barat", "Kalimantan Tengah",
    "Kalimantan Selatan", "Kalimantan Timur", "Kalimantan Utara", "Sulawesi Utara", "Gorontalo", "Sulawesi Tengah",
    "Sulawesi Barat", "Sulawesi Selatan", "Sulawesi Tenggara", "Maluku", "Maluku Utara", "Papua", "Papua Barat",
    "Papua Barat Daya", "Papua Selatan", "Papua Tengah", "Papua Pegunungan")
ALIASES = {"daerah istimewa yogyakarta": "DI Yogyakarta", "d.i. yogyakarta": "DI Yogyakarta", "d.i yogyakarta": "DI Yogyakarta",
    "daerah khusus ibukota jakarta": "DKI Jakarta", "daerah khusus jakarta": "DKI Jakarta", "bangka belitung": "Kepulauan Bangka Belitung",
    "nanggroe aceh darussalam": "Aceh", "nanggroe aceh darussalam (nad)": "Aceh"}
NAMES = {**{p.lower(): p for p in PROVINCES}, **ALIASES}
STREET = re.compile(r"^(jl|jln|jalan|gg|gang|kel|kelurahan|kec|kecamatan|desa|rt|rw|no|blok|komplek|perum|ruko)\b|\d", re.IGNORECASE)


def _title(text):
    return " ".join((text or "").split()).title()


def province(text):
    """"DKI JAKARTA", "d.i. yogyakarta" → the one name; a place outside the list keeps its own, tidied."""
    clean = " ".join((text or "").split())
    return NAMES.get(clean.lower()) or _title(clean)


def city(text):
    """"KOTA BANDUNG" and "Bandung" are one city; "Kabupaten Bandung" is another ("Kab. Bandung")."""
    name = re.sub(r"^(Kabupaten|Kab\.?)\s+", "Kab. ", _title(text))
    return re.sub(r"^Kota\s+(Administrasi\s+)?|^Kota\.\s*", "", name)


def from_address(address):
    """(province, city) of "Jl. Asia Afrika 8, Bandung, Jawa Barat 40111"; ("", "") when no province is written."""
    parts = [re.sub(r"[\s.]*\b\d{5}\b[\s.]*$", "", p).strip() for p in re.split(r"[,\n;]", address or "")]
    parts = [p for p in parts if p and p.lower() != "indonesia"]
    for n in range(len(parts) - 1, -1, -1):
        found = NAMES.get(" ".join(parts[n].lower().split()))
        if found:
            before = parts[n - 1] if n else ""
            return found, "" if not before or "*" in before or STREET.search(before) else city(before)
    return "", ""
