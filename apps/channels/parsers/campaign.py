"""A flash sale / campaign item file (Seller Center download or the seller's own sheet) → ``SKU; harga; kuota`` lines.

Column names are matched loosely, in Indonesian and English, because Shopee and TikTok Shop word their campaign
sheets differently and change them: the SKU (a size's SKU before the parent's), the campaign price and the campaign
stock (quota). A per-buyer purchase limit ("Batas pembelian", "Purchase limit") is never taken as the quota.
Not yet checked against a real downloaded campaign file."""
import re

from apps.channels.parsers._sheet import rows_of
from apps.channels.parsing import ChannelImportError

HEADER_ROWS = 15     # the titles may sit under a few instruction rows

# Most specific first: the first header that matches a list wins for that column.
SKU_WORDS = ("sku variasi", "sku varian", "variation sku", "seller sku", "sku penjual", "sku", "kode barang", "kode")
PRICE_WORDS = ("harga flash sale", "flash sale price", "harga kampanye", "campaign price", "harga promo",
    "promo price", "promotion price", "harga diskon", "discounted price", "deal price", "harga setelah diskon",
    "harga")
QUOTA_WORDS = ("stok flash sale", "flash sale stock", "stok kampanye", "campaign stock", "stok promo",
    "promotion stock", "kuota", "quota", "total quantity limit", "jumlah kampanye", "stok")
NEVER_QUOTA = ("batas pembelian", "purchase limit", "limit per buyer", "per pembeli", "per buyer", "saat ini", "current", "gudang")
NEVER_PRICE = ("harga normal", "harga asli", "original price", "harga awal", "normal price", "harga saat ini",
    "current price")
NEVER_SKU = ("sku induk", "parent sku", "kode induk")


def _norm(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _find(titles, words, never=()):
    for word in words:
        for position, title in enumerate(titles):
            if word in title and not any(bad in title for bad in never):
                return position
    return None


def _header(rows):
    for number, row in enumerate(rows[:HEADER_ROWS]):
        titles = [_norm(cell) for cell in row]
        sku = _find(titles, SKU_WORDS, NEVER_SKU)
        price = _find(titles, PRICE_WORDS, NEVER_PRICE)
        if sku is not None and price is not None and sku != price:
            quota = _find(titles, QUOTA_WORDS, NEVER_QUOTA)
            parent = _find(titles, ("sku induk", "parent sku", "kode induk"))
            return number, sku, price, quota, parent
    raise ChannelImportError("Kolom SKU dan harga kampanye tidak ditemukan di file. Pakai judul kolom seperti "
        "\"SKU\", \"Harga flash sale\" dan \"Stok kampanye\".")


def _cell(row, position):
    if position is None or position >= len(row):
        return ""
    return str(row[position] or "").strip()


def parse_campaign_items(upload):
    """→ ``(lines, skipped)``: one ``SKU; harga; kuota`` text per item row (the quota empty when the file has no
    stock column), and how many rows had no SKU or no price (instruction rows, a parent row without its own price)."""
    rows = rows_of(upload)
    start, sku_at, price_at, quota_at, parent_at = _header(rows)
    lines, skipped = [], 0
    for row in rows[start + 1:]:
        if not any(str(cell or "").strip() for cell in row):
            continue
        code = _cell(row, sku_at) or _cell(row, parent_at)
        price = _cell(row, price_at)
        if not code or not price or not re.search(r"\d", price):
            skipped += 1
            continue
        lines.append(f"{code}; {price}; {_cell(row, quota_at)}")
    if not lines:
        raise ChannelImportError("Tidak ada baris barang dengan SKU dan harga kampanye di file ini.")
    return lines, skipped
