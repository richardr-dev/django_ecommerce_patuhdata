"""
Parse Shopee Seller Center order exports (.xlsx, or the same columns as .csv) into MarketplaceOrder objects.

Shopee's native export masks phone numbers, partial names, and partial addresses.
We use Username (Pembeli) as the buyer identifier since it is always unmasked.
Unpaid orders are skipped; cancelled and returned ones are imported so their state is tracked.

Prices: the sale is booked at **Harga Awal** (the list price) less the discount the seller paid for
(**Diskon Dari Penjual**, a line total). What Shopee paid for (Diskon Dari Shopee, flash-sale subsidies) stays in
the sale, because Shopee pays it to the seller with the payout; this is the same rule as the TikTok Shop parser
(original price less seller discount). "Harga Setelah Diskon" already has both discounts taken off, so it is
used only when the file has no Harga Awal. Discounts are summed over every row of an order.
"""
from collections import OrderedDict
from decimal import Decimal

from apps.channels.adapters import (
    STATE_CANCELLED,
    STATE_UNPAID,
    MarketplaceOrder,
    OrderLine,
    normalize_state,
    parse_marketplace_time,
)
from apps.channels.parsing import ChannelImportError, parse_amount

from ._sheet import get as _cell
from ._sheet import rows_of

# Map internal keys → Shopee column header text.
# Shopee may add or reorder columns between exports; we match by name, not position.
_COLS = {
    "order_id":        "No. Pesanan",
    "status":          "Status Pesanan",
    "tracking":        "No. Resi",
    "courier":         "Opsi Pengiriman",
    "sku_parent":      "SKU Induk",
    "product_name":    "Nama Produk",
    "sku_ref":         "Nomor Referensi SKU",
    "variation":       "Nama Variasi",
    "list_price":      "Harga Awal",
    "unit_price":      "Harga Setelah Diskon",
    "quantity":        "Jumlah",
    "returned":        "Returned quantity",
    "seller_discount": "Diskon Dari Penjual",
    "shopee_discount": "Diskon Dari Shopee",
    "shipping_cost":   "Ongkos Kirim Dibayar oleh Pembeli",
    "total":           "Total Pembayaran",
    "username":        "Username (Pembeli)",
    "recipient_name":  "Nama Penerima",
    "phone_masked":    "No. Telepon",
    "address":         "Alamat Pengiriman",
    "city":            "Kota/Kabupaten",
    "province":        "Provinsi",
    "created":         "Waktu Pesanan Dibuat",
    "paid":            "Waktu Pembayaran Dilakukan",
}
# Other names a column has carried in Shopee's exports.
_ALSO = {"returned": ("Jumlah Dikembalikan", "Jumlah Retur")}

# Orders nobody paid for are not sales, so they are not imported. Cancelled and returned
# orders are imported: they show the cancellation rate and take back a sale already booked.
def _is_unpaid(status):
    return normalize_state(status) == STATE_UNPAID

_REQUIRED_KEYS = {"order_id", "product_name", "unit_price", "quantity"}


def _build_col_index(header_row):
    """Return {internal_key: col_index} resolved from the header row."""
    name_to_idx = {str(v or "").strip().lower(): i for i, v in enumerate(header_row)}
    index = {}
    for key, col in _COLS.items():
        for name in (col, *_ALSO.get(key, ())):
            if name.lower() in name_to_idx:
                index[key] = name_to_idx[name.lower()]
                break
    if "unit_price" not in index and "list_price" in index:
        index["unit_price"] = index["list_price"]
    missing = _REQUIRED_KEYS - set(index)
    if missing:
        col_names = ", ".join(_COLS[k] for k in sorted(missing))
        raise ChannelImportError(
            f"File bukan format ekspor Shopee. Kolom wajib tidak ditemukan: {col_names}"
        )
    return index


def _get(row, index, key, default=""):
    value = _cell(row, index, key, default)
    return value if isinstance(value, str) else str(value)


def _money(row, index, key):
    value = _get(row, index, key)
    return abs(parse_amount(value)) if value else Decimal(0)


def _extract_courier(courier_str):
    """'Reguler (Cashless)-Ninja Xpress' → 'Ninja Xpress'"""
    return courier_str.rsplit("-", 1)[-1].strip() if courier_str else ""


def _sku(row, index):
    """Best available SKU: Nomor Referensi SKU → SKU Induk → descriptive placeholder.

    When neither is set the seller hasn't configured Nomor Referensi SKU in Shopee.
    The placeholder produces a clear error from _resolve_sku so the seller knows what to fix.
    """
    for key in ("sku_ref", "sku_parent"):
        val = _get(row, index, key)
        if val:
            return val
    name = _get(row, index, "product_name")
    variation = _get(row, index, "variation")
    display = f"{name} {variation}".strip()[:47]  # "[Tanpa SKU: " + 47 + "]" = 60, the width of an invoice line's SKU
    return f"[Tanpa SKU: {display}]"


def _buyer_name(row, index):
    name = _get(row, index, "recipient_name")
    # Shopee masks names with asterisks; fall back to username when masked.
    if name and "*" not in name:
        return name
    username = _get(row, index, "username")
    return f"@{username}" if username else "Pembeli Shopee"


def _phone(row, index):
    # Shopee always masks the phone number. The username is unique and always visible.
    return _get(row, index, "username") or "-"


def _address(row, index):
    parts = filter(None, [
        _get(row, index, "address"),
        _get(row, index, "city"),
        _get(row, index, "province"),
    ])
    return ", ".join(parts) or "-"


def _price_and_discount(row, index, quantity):
    """``(unit price booked, seller discount of this line)``: Harga Awal less Diskon Dari Penjual (see the module
    note). A file whose discount columns are empty while Harga Awal is above Harga Setelah Diskon counts the gap
    as the seller's discount, so a sale is never booked above what the seller agreed to."""
    after = _money(row, index, "unit_price")
    if "list_price" not in index:
        return after, Decimal(0)
    listed = _money(row, index, "list_price") or after
    seller = _money(row, index, "seller_discount")
    shopee = _money(row, index, "shopee_discount")
    if not seller and not shopee and listed > after:
        seller = (listed - after) * quantity
    return listed, seller


def parse_shopee_xlsx(upload):
    """Parse a Shopee Seller Center export (.xlsx or .csv).

    Returns ``(list[MarketplaceOrder], skipped_count)``: skipped are orders nobody paid for.
    upload may be a Django uploaded file or a file path/file object.
    """
    rows = rows_of(upload)
    if not rows:
        raise ChannelImportError("File Excel kosong.")

    index = _build_col_index(rows[0])

    if len(rows) < 2:
        raise ChannelImportError("File Excel kosong (tidak ada data pesanan).")

    grouped = OrderedDict()
    skipped_ids: set[str] = set()

    for row_num, row in enumerate(rows[1:], start=2):
        order_id = _get(row, index, "order_id")
        if not order_id:
            continue

        status = _get(row, index, "status")
        if _is_unpaid(status):
            # Count unique cancelled order IDs, not rows, so multi-line orders aren't inflated.
            skipped_ids.add(order_id)
            continue

        try:
            quantity = int(parse_amount(_get(row, index, "quantity") or "0"))
            if quantity <= 0:
                raise ChannelImportError("jumlah harus lebih dari 0")
            unit_price, seller_discount = _price_and_discount(row, index, quantity)
            returned = int(parse_amount(_get(row, index, "returned") or "0"))
        except ChannelImportError as exc:
            raise ChannelImportError(f"Baris {row_num}: {exc}") from exc

        line = OrderLine(
            sku=_sku(row, index),
            quantity=quantity,
            unit_price=unit_price,
            name=_get(row, index, "product_name"),
            returned=max(0, min(returned, quantity)),
        )
        head = grouped.setdefault(order_id, {"row": row, "lines": [], "status": status,
            "discount": Decimal(0), "rows": []})
        head["rows"].append(row_num)
        head["lines"].append(line)
        head["discount"] += seller_discount

    # Cancelled orders that also appear as completed (re-ordered) shouldn't be counted twice.
    skipped = len(skipped_ids - set(grouped))

    orders = []
    for order_id, head in grouped.items():
        row = head["row"]
        lines = head["lines"]
        status = head["status"]
        # Every unit came back: the whole sale is a return. Some units: the sale stands and those units are
        # credited (``lifecycle.apply_partial_returns``).
        if (sum(line.returned for line in lines) >= sum(line.quantity for line in lines) > 0
                and normalize_state(status) not in {STATE_CANCELLED, STATE_UNPAID}):
            status = "Pengembalian"
        orders.append(MarketplaceOrder(
            external_id=order_id[:80],
            buyer_name=_buyer_name(row, index),
            phone=_phone(row, index),
            address=_address(row, index),
            lines=lines,
            rows=head["rows"],
            shipping_cost=_money(row, index, "shipping_cost"),
            discount=head["discount"],
            courier=_extract_courier(_get(row, index, "courier")),
            tracking_number=_get(row, index, "tracking"),
            status_text=status,
            placed_at=parse_marketplace_time(_cell(row, index, "created", None)),
            paid_at=parse_marketplace_time(_cell(row, index, "paid", None)),
            raw={
                "shopee_status": head["status"],
                "shopee_username": _get(row, index, "username"),
                "city": _get(row, index, "city"),
                "province": _get(row, index, "province"),
            },
        ))

    return orders, skipped
