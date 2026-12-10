"""What this customer paid last: the invoice form shows it under each line so the person sees at a glance whether today's
price is higher or lower than the last sale (Accurate's "harga terakhir"). Reads only.

One entry per sellable item (``v<variant id>`` for a size, else the product id), taken from the customer's newest live
invoices; the price is per base unit (a line sold per dus is divided by its factor) and is the list price before the
line discount, which is what the form's price box holds."""
from decimal import ROUND_HALF_UP, Decimal

from .models import Invoice, InvoiceItem

LOOKBACK = 400  # newest invoice lines read; enough for a regular buyer, bounded for a busy one


def for_customer(store, customer):
    """``{item key: {"price": "80000", "date": "2026-11-02", "number": "INV/…", "qty": 3}}`` newest sale per item."""
    if customer is None:
        return {}
    lines = (InvoiceItem.objects.filter(invoice__store=store, invoice__order__customer=customer, product__isnull=False)
        .exclude(invoice__status__in=(Invoice.STATUS_DRAFT, Invoice.STATUS_VOID))
        .exclude(invoice__order__order_type="opening")
        .select_related("invoice").order_by("-invoice__issued_on", "-invoice__created_at", "-id")[:LOOKBACK])
    found = {}
    for line in lines:
        key = f"v{line.variant_id}" if line.variant_id else str(line.product_id)
        if key in found:
            continue
        factor = Decimal(line.unit_factor or 1)
        price = (Decimal(line.unit_price) / factor).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        found[key] = {"price": str(price), "date": line.invoice.issued_on.isoformat(), "number": line.invoice.number,
            "qty": line.quantity}
    return found
