"""
Parse Tokopedia / TikTok Shop Seller Center order exports (.xlsx or .csv) into MarketplaceOrder objects.

The export usually has two header rows: row 1 is column names, row 2 is descriptions ("Platform unique
order ID."). Row 2 is skipped only when it is such a description, so a file without it keeps its first order. Phone numbers, names, and addresses are
masked by Tokopedia. Buyer Username (also partially masked) is used as the
ChannelBuyer external_id. Unpaid orders are skipped; cancelled and returned ones are imported so their state is tracked.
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

_COLS = {
    "order_id":        "Order ID",
    "status":          "Order Status",
    "seller_sku":      "Seller SKU",
    "product_name":    "Product Name",
    "variation":       "Variation",
    "quantity":        "Quantity",
    "unit_price":      "SKU Unit Original Price",
    "seller_discount": "SKU Seller Discount",
    "shipping_fee":    "Shipping Fee After Discount",
    "tracking":        "Tracking ID",
    "courier":         "Shipping Provider Name",
    "buyer_username":  "Buyer Username",
    "recipient":       "Recipient",
    "phone":           "Phone #",
    "province":        "Province",
    "city":            "Regency and City",
    "address":         "Detail Address",
    "return_type":     "Cancelation/Return Type",
    "return_qty":      "Sku Quantity of return",
    "created":         "Created Time",
    "paid":            "Paid Time",
}

# Orders nobody paid for are not sales, so they are not imported. Cancelled and returned
# orders are imported: they show the cancellation rate and take back a sale already booked.
def _is_unpaid(status):
    return normalize_state(status) == STATE_UNPAID

_REQUIRED_KEYS = {"order_id", "product_name", "quantity", "unit_price"}


def _build_col_index(header_row):
    name_to_idx = {str(v or "").strip().lower(): i for i, v in enumerate(header_row)}
    index = {key: name_to_idx[col.lower()] for key, col in _COLS.items() if col.lower() in name_to_idx}
    missing = _REQUIRED_KEYS - set(index)
    if missing:
        col_names = ", ".join(_COLS[k] for k in missing)
        raise ChannelImportError(
            f"File bukan format ekspor Tokopedia. Kolom wajib tidak ditemukan: {col_names}"
        )
    return index


def _get(row, index, key, default=""):
    value = _cell(row, index, key, default)
    return value if isinstance(value, str) else str(value)


def _is_description(row, index):
    """The second header row: Order ID holds a sentence ("Platform unique order ID."), never a number."""
    order_id = _get(row, index, "order_id")
    return bool(order_id) and not any(ch.isdigit() for ch in order_id)


def _sku(row, index):
    val = _get(row, index, "seller_sku")
    if val:
        return val
    name = _get(row, index, "product_name")
    variation = _get(row, index, "variation")
    display = f"{name} {variation}".strip()[:47]  # "[Tanpa SKU: " + 47 + "]" = 60, the width of an invoice line's SKU
    return f"[Tanpa SKU: {display}]"


def _buyer_name(row, index):
    name = _get(row, index, "recipient")
    if name and "*" not in name:
        return name
    username = _get(row, index, "buyer_username")
    return f"@{username}" if username else "Pembeli Tokopedia"


def _phone(row, index):
    # Tokopedia always masks phone. Use buyer username as identifier.
    return _get(row, index, "buyer_username") or "-"


def _address(row, index):
    parts = [p for p in [
        _get(row, index, "address"),
        _get(row, index, "city"),
        _get(row, index, "province"),
    ] if p]
    return ", ".join(parts) or "-"


def parse_tokopedia_xlsx(upload):
    """Parse a Tokopedia / TikTok Shop Seller Center export (.xlsx or .csv).

    Returns (list[MarketplaceOrder], skipped_count).
    """
    rows = rows_of(upload)
    if not rows:
        raise ChannelImportError("File Excel kosong.")

    index = _build_col_index(rows[0])

    # Row 1 = column names; row 2 = descriptions in most exports (skipped only when it is one).
    first = 2 if len(rows) > 1 and _is_description(rows[1], index) else 1
    data_rows = rows[first:]
    if not data_rows:
        raise ChannelImportError("File Excel kosong (tidak ada data pesanan).")

    grouped: OrderedDict = OrderedDict()
    skipped_ids: set = set()

    for row_num, row in enumerate(data_rows, start=first + 1):
        order_id = _get(row, index, "order_id")
        if not order_id:
            continue

        status = _get(row, index, "status")
        if _is_unpaid(status):
            skipped_ids.add(order_id)
            continue

        try:
            raw_qty = _get(row, index, "quantity") or "0"
            quantity = int(parse_amount(raw_qty))
            if quantity <= 0:
                raise ChannelImportError("jumlah harus lebih dari 0")
            unit_price = parse_amount(_get(row, index, "unit_price"))
            returned = int(parse_amount(_get(row, index, "return_qty") or "0"))
        except ChannelImportError as exc:
            raise ChannelImportError(f"Baris {row_num}: {exc}") from exc

        line = OrderLine(
            sku=_sku(row, index),
            quantity=quantity,
            unit_price=unit_price,
            name=_get(row, index, "product_name"),
            returned=max(0, min(returned, quantity)),
        )

        head = grouped.setdefault(order_id, {
            "row": row,
            "lines": [],
            "status": status,
            "seller_discount": Decimal(0),
            "sold": 0, "returned": 0, "return_type": "", "rows": [],
        })
        head["rows"].append(row_num)
        head["lines"].append(line)
        head["sold"] += quantity
        head["return_type"] = head["return_type"] or _get(row, index, "return_type")
        head["returned"] += line.returned

        # Accumulate per-line seller discounts into order-level total
        raw_discount = _get(row, index, "seller_discount") or "0"
        try:
            head["seller_discount"] += abs(parse_amount(raw_discount))
        except ChannelImportError as exc:
            raise ChannelImportError(f"Baris {row_num}: {exc}") from exc

    skipped = len(skipped_ids - set(grouped))

    orders = []
    for order_id, head in grouped.items():
        row = head["row"]
        # A finished order whose every unit came back is a return; a part-return stays a sale and the units
        # that came back are credited (``lifecycle.apply_partial_returns``).
        if (head["returned"] >= head["sold"] > 0
                and normalize_state(head["status"]) not in {STATE_CANCELLED, STATE_UNPAID}):
            head["status"] = "Pengembalian"
        orders.append(MarketplaceOrder(
            external_id=order_id[:80],
            buyer_name=_buyer_name(row, index),
            phone=_phone(row, index),
            address=_address(row, index),
            lines=head["lines"],
            rows=head["rows"],
            shipping_cost=parse_amount(_get(row, index, "shipping_fee")),
            discount=head["seller_discount"],
            courier=_get(row, index, "courier"),
            tracking_number=_get(row, index, "tracking"),
            status_text=head["status"],
            placed_at=parse_marketplace_time(_cell(row, index, "created", None)),
            paid_at=parse_marketplace_time(_cell(row, index, "paid", None)),
            raw={
                "tokopedia_status": head["status"],
                "tokopedia_username": _get(row, index, "buyer_username"),
                "city": _get(row, index, "city"),
                "province": _get(row, index, "province"),
            },
        ))

    return orders, skipped
