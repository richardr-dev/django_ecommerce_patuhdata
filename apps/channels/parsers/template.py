"""The Patuhdata order template (CSV, one row per product line), for platforms without an export parser."""
import csv
import io
from collections import OrderedDict

from apps.channels.adapters import MarketplaceOrder, OrderLine
from apps.channels.parsing import ChannelImportError, parse_amount


def parse_orders_csv(upload):
    """Group the Patuhdata order template (one row per product line) into MarketplaceOrders."""
    text = upload.read().decode("utf-8-sig") if hasattr(upload, "read") else upload
    rows = csv.DictReader(io.StringIO(text))
    rows.fieldnames = [name.strip().lower() for name in rows.fieldnames or []]
    missing = {"order_id", "sku", "quantity", "unit_price"} - set(rows.fieldnames)
    if missing:
        raise ChannelImportError(f"Kolom wajib tidak ada: {', '.join(sorted(missing))}")
    grouped = OrderedDict()
    for number, row in enumerate(rows, start=2):
        order_id = (row.get("order_id") or "").strip()
        if not order_id:
            continue
        try:
            quantity = int(parse_amount(row.get("quantity")))
            if quantity <= 0:
                raise ChannelImportError("jumlah harus lebih dari 0")
            line = OrderLine(sku=(row.get("sku") or "").strip(), quantity=quantity,
                unit_price=parse_amount(row.get("unit_price")))
        except ChannelImportError as error:
            raise ChannelImportError(f"Baris {number}: {error}") from error
        head = grouped.setdefault(order_id, {"row": row, "lines": [], "rows": []})
        head["rows"].append(number)
        head["lines"].append(line)
    return [MarketplaceOrder(external_id=order_id[:80], rows=head["rows"],
        buyer_name=(head["row"].get("buyer_name") or "").strip(),
        phone=(head["row"].get("phone") or "").strip(),
        address=(head["row"].get("address") or "").strip(), lines=head["lines"],
        shipping_cost=parse_amount(head["row"].get("shipping_cost")),
        discount=parse_amount(head["row"].get("discount")),
        courier=(head["row"].get("courier") or "").strip(),
        tracking_number=(head["row"].get("tracking_number") or "").strip(), raw=dict(head["row"]))
        for order_id, head in grouped.items()]

