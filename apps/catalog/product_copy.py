"""Salin produk (2026-12-12, user: "please continue on the product"): a new product page filled from an existing
one, for the next colour, model or season of an article. Everything that describes the product is copied; what
makes it a different item is not: SKU, barcode, model number, photos, stock and history. Each size row comes with
its colour, size, own attributes, prices and weight, its SKU empty for the person to type (the SKU rule: typed,
never built). Nothing is saved until the page is saved like any new product."""
from decimal import Decimal

from django.db.models.fields.files import FieldFile
from django.forms.models import model_to_dict

# Never copied: they identify the item itself, or are not product fields on the page.
LEFT_OUT = ("sku", "barcode", "model_number", "photos", "initial_stock", "warehouse", "slug")


def form_initial(product, form_class):
    names = [name for name in form_class.base_fields if name not in LEFT_OUT]
    # A file (digital product) belongs to that product only; a whole amount shows as 150000, not 150000.00.
    initial = {key: _plain(value) for key, value in model_to_dict(product, fields=names).items()
        if value is not None and not isinstance(value, FieldFile)}
    initial["name"] = f"{product.name} (salinan)"
    initial["attributes_text"] = "\n".join(f"{key}: {value}" for key, value in (product.attributes or {}).items())
    return initial


def variant_rows(product):
    rows = []
    for variant in product.variants.filter(is_active=True).select_related("group").order_by(
            "group__position", "group_id", "id"):
        attrs = variant.attributes or {}
        colour = variant.group.name if variant.group_id else attrs.get("Varian", "")
        size = attrs.get("Ukuran", "")
        if not colour and not size and "/" in variant.name:
            parts = [part.strip() for part in variant.name.split("/") if part.strip()]
            colour, size = parts[0], " / ".join(parts[1:])
        rows.append({"variant_name": colour, "size": size, "name": variant.name,
            "attributes": {k: v for k, v in attrs.items() if k not in ("Varian", "Ukuran")},
            "price": _plain(variant.price if variant.price is not None else product.price),
            "cost_price": _plain(variant.cost_price if variant.cost_price is not None else product.cost_price),
            "weight_grams": variant.weight_grams, "stock": 0, "is_active": True})
    return rows


def _plain(value):
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return int(value)
    return value
