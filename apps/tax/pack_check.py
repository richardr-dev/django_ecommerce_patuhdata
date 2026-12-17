"""Cek kemas: the packer scans every piece of an order before it ships (2026-12-17, the warehouse kit).

The page lists the invoice's goods lines in base units (2 dus of 12 = 24 pieces) with every code a scanner may read
(SKU, barcode, SKU aliases). Scanning counts per line in the browser; "Selesai" sends the counts and ``record`` checks
them again on the server: every line exactly what was sold, nothing else. It books nothing and moves no stock (the
invoice already took the goods off the shelf); it only logs ``invoice.pack_checked`` so the invoice's history says who
packed it and when. A wrong size, a missing piece or one too many is shown while scanning and refused at the end."""
from django.db.models import Q

from apps.shops.audit import log as audit_log

from .models import Invoice


class PackError(ValueError):
    pass


def find(store, text, user=None):
    """Invoices matching a typed or scanned number: invoice number, marketplace order number or resi."""
    from apps.shops import sites
    text = (text or "").strip()
    if not text:
        return []
    found = Invoice.objects.filter(store=store).exclude(status=Invoice.STATUS_VOID).filter(
        Q(number__iexact=text) | Q(order__external_order_id__iexact=text)
        | Q(order__external_order_id__istartswith=f"{text}~") | Q(order__tracking_number__iexact=text))
    if user is not None:
        found = sites.scope(found, user, store, "warehouse")
    return list(found.select_related("order").order_by("-issued_on", "-number")[:20])


def lines(invoice):
    """``[{"id", "label", "sku", "expected", "codes"}]``: one row per goods line, in pieces."""
    from apps.catalog.models import SkuAlias
    items = list(invoice.items.filter(product__isnull=False).select_related("product", "variant").order_by("pk"))
    aliases = {}
    for alias, product_id, variant_id in SkuAlias.objects.filter(store=invoice.store).values_list(
            "alias", "product_id", "variant_id"):
        aliases.setdefault((product_id, variant_id), []).append(alias.lower())
    rows = []
    for item in items:
        goods = item.variant or item.product
        expected = int(item.quantity * (item.unit_factor or 1))
        codes = {goods.sku.lower(), (goods.barcode or "").lower(), *aliases.get((item.product_id, item.variant_id), [])}
        rows.append({"id": item.pk, "label": f"{item.product.name} / {item.variant.name}" if item.variant_id
            else item.product.name, "sku": goods.sku, "expected": expected, "codes": sorted(c for c in codes if c)})
    return rows


def last_check(invoice):
    from apps.shops.models import AuditLog
    return AuditLog.objects.filter(store=invoice.store, action="invoice.pack_checked", object_type="Invoice",
        object_id=str(invoice.pk)).select_related("actor").order_by("-created_at").first()


def record(invoice, counted, *, actor):
    """``counted`` maps a line id to the pieces scanned. Every line must match exactly."""
    if invoice.status == Invoice.STATUS_VOID:
        raise PackError("Invoice ini sudah dibatalkan; jangan dikirim.")
    rows = lines(invoice)
    if not rows:
        raise PackError("Invoice ini tidak punya barang untuk dikemas.")
    wrong = []
    for row in rows:
        got = int(counted.get(row["id"], 0) or 0)
        if got < row["expected"]:
            wrong.append(f"{row['label']} kurang {row['expected'] - got}")
        elif got > row["expected"]:
            wrong.append(f"{row['label']} lebih {got - row['expected']}")
    extra = [key for key in counted if key not in {row["id"] for row in rows}]
    if extra:
        wrong.append("ada barang yang bukan dari invoice ini")
    if wrong:
        raise PackError("Kemasan belum cocok: " + "; ".join(wrong) + ".")
    pieces = sum(row["expected"] for row in rows)
    audit_log(invoice.store, actor, "invoice.pack_checked", invoice, nomor=invoice.number, barang=pieces)
    return pieces
