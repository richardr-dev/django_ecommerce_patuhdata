"""Halaman produk (2026-12-31, user: "product view untuk professional"): one read-only page per product, opened from
Semua produk, Stok gudang & toko and the search box. Changing a product stays on its form.

The stock figures are those of the product list (``orders/views._product_rows`` with ``stock_overview.add_sides``) and
the sales follow its rule (``product_activity.sold_lines``: 30 days, invoiced or not yet paid, returns not taken off),
so the page never disagrees with the row that opened it. Reads only."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from .product_activity import DAYS, sold_lines

NO_COLOUR = "Tanpa warna"
RECENT = 10


def _sales(product):
    """``(units per variant id, [channel rows])`` of the last ``DAYS`` days. A mitra's sale is named by the
    marketplace it was sold on and the mitra, so "Shopee" of the shop itself and of a mitra stay apart."""
    from apps.orders.models import Order, OrderItem
    lines = sold_lines(OrderItem.objects.filter(product=product,
        order__created_at__gte=timezone.now() - timedelta(days=DAYS)))
    per_variant, channels = defaultdict(int), defaultdict(lambda: {"units": 0, "value": Decimal(0)})
    for row in lines.values("variant", "order__channel", "order__ab_shop_source",
            "order__consignment_partner__name").annotate(units=Sum("quantity"), value=Sum("line_total")).order_by():
        per_variant[row["variant"]] += row["units"]
        order = Order(channel=row["order__channel"], ab_shop_source=row["order__ab_shop_source"])
        mitra = row["order__consignment_partner__name"] or ("Mitra" if row["order__channel"] == "abshop" else "")
        cell = channels[(str(order.sold_on), mitra)]
        cell["units"] += row["units"]
        cell["value"] += row["value"]
    top = max((c["units"] for c in channels.values()), default=0)
    rows = [{"label": label, "mitra": mitra, **cell, "bar": round(cell["units"] * 100 / top, 1) if top else 0}
        for (label, mitra), cell in channels.items()]
    return per_variant, sorted(rows, key=lambda r: (-r["units"], r["label"], r["mitra"]))


def _matrix(groups):
    """Colour × size with free stock, or ``None`` when a table of sizes says it better (one SKU, or rows whose
    varian and size are not both known). A cell is ``None`` for a size that colour is not sold in."""
    from apps.channels.size_analysis import size_order
    active = [(g["name"] or NO_COLOUR, [s for s in g["sizes"] if s["variant"].is_active]) for g in groups]
    active = [(name, sizes) for name, sizes in active if sizes]
    names = sorted({s["size"] for _, sizes in active for s in sizes}, key=size_order)
    if len(names) < 2 or (len(active) == 1 and len(names) != len(active[0][1])):
        return None
    rows, totals = [], dict.fromkeys(names, 0)
    for name, sizes in active:
        cells = dict.fromkeys(names)
        for s in sizes:
            cells[s["size"]] = (cells[s["size"]] or 0) + s["stock"]
            totals[s["size"]] += s["stock"]
        rows.append({"name": name, "cells": list(cells.values()), "total": sum(s["stock"] for s in sizes)})
    return {"sizes": names, "rows": rows, "totals": list(totals.values()), "total": sum(totals.values()),
        "many": len(rows) > 1}


def _facts(product):
    """The filled-in details, in reading order. An empty field is left out instead of printed as a dash."""
    dims = [product.length_cm, product.width_cm, product.height_cm]
    warranty = product.get_warranty_type_display() if product.warranty_type else ""
    if warranty and product.warranty_months:
        warranty = f"{warranty}, {product.warranty_months} bulan"
    facts = [("Merek", product.brand), ("Model / no. artikel", product.model_number), ("Warna", product.color),
        ("Ukuran", product.size), ("Bahan", product.material), ("Satuan", product.base_unit),
        ("Berat", f"{product.weight_grams} gram" if product.weight_grams else ""),
        ("Ukuran paket", " × ".join(map(str, dims)) + " cm" if all(dims) else ""),
        ("Kondisi", product.get_condition_display()), ("Negara asal", product.country_of_origin),
        ("Garansi", warranty), ("No. BPOM", product.bpom_number), ("No. halal", product.halal_number),
        ("No. SNI", product.sni_number), ("Lot & kedaluwarsa", "Dilacak" if product.tracks_lots else "")]
    return [(k, v) for k, v in facts if v] + [(k, v) for k, v in (product.attributes or {}).items() if v]


def build(product, row, *, moves=None):
    """``row``: the product's row of the product list, every size included. ``moves``: the stock movements this person
    may see (``inventory_reports.movement_log``), already narrowed to the product."""
    from apps.accounting import inventory_reports
    from apps.channels.size_analysis import size_order
    per_variant, channels = _sales(product)
    skus = []
    for group in row["groups"]:
        for size in sorted(group["sizes"], key=lambda s: (not s["variant"].is_active, size_order(s["size"]))):
            size["sold"] = per_variant.get(size["variant"].pk, 0)
            skus.append({**size, "colour": group["name"]})
    costs = [s["cost"] for s in skus if s["cost"] is not None and s["variant"].is_active]
    if not skus and product.cost_price is not None:
        costs = [product.cost_price]
    page = list(moves[:RECENT]) if moves is not None else []
    docs = inventory_reports.documents(page)
    return {"skus": skus, "colours": any(s["colour"] for s in skus), "matrix": _matrix(row["groups"]),
        "channels": channels, "sold": sum(c["units"] for c in channels), "omzet": sum(c["value"] for c in channels),
        "days": DAYS, "cost_low": min(costs, default=None), "cost_high": max(costs, default=None),
        "no_cost": sum(1 for s in skus if s["variant"].is_active and s["cost"] is None) if skus
            else int(product.cost_price is None),
        "facts": _facts(product), "moves": [inventory_reports.log_row(m, docs) for m in page]}
