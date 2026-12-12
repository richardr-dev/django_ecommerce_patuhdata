"""Riwayat perubahan produk (2026-12-12, user: "continue implementing this, what else is missing"): what a save of
the product page or a bulk change on the product list changed, old → new, kept in the audit log beside who and
when, and shown on the product page. Before this a product's price or harga pokok could change without a trace."""
from decimal import Decimal


def _money(value):
    if value is None:
        return "-"
    value = Decimal(value)
    return f"{value:,.0f}".replace(",", ".") if value == value.to_integral_value() else f"{value:,.2f}"


def snapshot(product_id):
    """The product as stored now, as text per line (read from the database, never from a bound form)."""
    from .models import Product
    product = Product.objects.select_related("category").get(pk=product_id)
    data = {"Nama": product.name, "Kategori": product.category.path if product.category_id else "-",
        "Merek": product.brand or "-", "Status": "Aktif" if product.is_active else "Nonaktif"}
    variants = list(product.variants.order_by("id"))
    if variants:
        for v in variants:
            data[f"Varian {v.sku}"] = (f"{v.name} · harga {_money(v.effective_price)} · pokok "
                f"{_money(v.cost_price if v.cost_price is not None else product.cost_price)}"
                f"{' · barcode ' + v.barcode if v.barcode else ''}{'' if v.is_active else ' · nonaktif'}")
    else:
        data.update({"SKU": product.sku, "Barcode": product.barcode or "-", "Harga jual": _money(product.price),
            "Harga pokok": _money(product.cost_price)})
    return data


def describe(before, after):
    """'Harga jual: 80.000 → 88.000 · Varian RUN-43: (baru) → …' (empty when nothing changed)."""
    parts = []
    for key in list(before) + [k for k in after if k not in before]:
        old, new = before.get(key, "(belum ada)"), after.get(key, "(dihapus)")
        if old != new:
            parts.append(f"{key}: {old} → {new}")
    return " · ".join(parts)[:2000]


def log_change(store, actor, product_id, before, action="products.updated", **details):
    """One audit row on the product when something changed; returns the text (empty: nothing logged)."""
    from apps.shops.audit import log

    from .models import Product
    changes = describe(before, snapshot(product_id))
    if changes:
        log(store, actor, action, Product(pk=product_id), changes=changes, **details)
    return changes
