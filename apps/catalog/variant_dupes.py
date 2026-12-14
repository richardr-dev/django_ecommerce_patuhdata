"""Sizes of one product entered twice: the same colour and size under two active SKUs.

A person who re-entered the sizes (an older "Black 36 / 36" next to "Black / 36") leaves both rows with stock, so
units are counted twice. Reads only; the fix is the product page (set the old row to 0, switch it off).
"""
import re

from .models import ProductVariant

COLOUR_KEYS = ("Warna", "warna", "Varian", "varian", "color", "colour", "Color")
SIZE_KEYS = ("Ukuran", "ukuran", "size", "Size")


def _parts(variant):
    attrs = variant.attributes if isinstance(variant.attributes, dict) else {}
    head, _, tail = (variant.name or "").rpartition(" / ")
    size = next((str(attrs[k]) for k in SIZE_KEYS if attrs.get(k)), "") or tail or ""
    colour = next((str(attrs[k]) for k in COLOUR_KEYS if attrs.get(k)), "")
    if not colour:
        colour = variant.group.name if variant.group_id and variant.group else head
    return key(colour, size, attrs)


def key(colour, size, attrs=None):
    """``(colour, SIZE, other attributes)`` as compared for a duplicate: the size's own digits taken out of the
    colour ("Black 36" + 36 is "black" + 36), case and joining marks ignored. The product page refuses a row whose
    key another active row of the product already has."""
    attrs = attrs if isinstance(attrs, dict) else {}
    size = (size or "").strip()
    words = [w for w in re.split(r"[\s/_-]+", (colour or "").lower()) if w and w != size.lower()]
    other = tuple(sorted((str(k).lower(), str(v).strip().lower()) for k, v in attrs.items()
        if k not in COLOUR_KEYS + SIZE_KEYS and str(v).strip()))
    return " ".join(words), size.upper(), other


def duplicate_sizes(store):
    """``[{"product", "label", "variants"}]``: one row per colour + size held by two or more active SKUs."""
    seen = {}
    for variant in ProductVariant.objects.filter(product__store=store, is_active=True).select_related(
            "product", "group").order_by("product_id", "pk"):
        colour, size, other = _parts(variant)
        if not size:
            continue
        seen.setdefault((variant.product_id, colour, size, other), []).append(variant)
    rows = []
    for (_, colour, size, _other), variants in seen.items():
        if len(variants) > 1:
            label = f"{colour.title()} / {size}" if colour else size
            rows.append({"product": variants[0].product, "label": label, "variants": variants})
    return rows
