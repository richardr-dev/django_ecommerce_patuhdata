"""Varian with sizes: one varian (a colour, a motif, a model) has one photo, its own fields and many sizes.

The SKU rule (retail standard, as Shopee / TikTok Shop / Shopify; user decision 2026-12-07): a product has one
**SKU induk** (the model code), and every item that is sold and counted has exactly **one SKU**: a product without
variants is that item itself; a product with variants has one SKU per colour × size, and its SKU induk then holds no
stock and is never sold. The varian (colour) is only a name, photo and fields grouping its sizes: it has **no SKU of
its own** (``VariantGroup.sku`` is kept for old rows and no longer used).

Each size is an ordinary ``ProductVariant`` with its own SKU, price and stock, so stock per warehouse, invoices,
marketplace SKU mapping and the books keep working on the size. The ``VariantGroup`` only describes the sizes and
shows them together. A size is named "<varian> / <size>" (e.g. "Hitam / 41") and carries
``{"Varian": "Hitam", <the varian's fields>..., "Ukuran": "41"}`` as its attributes.

A new size starts with stock 0: quantities come in through Kelola stok, a receipt or Penyesuaian stok (never by
writing the stock here)."""
import re

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from .models import Product, ProductUnit, ProductVariant, VariantGroup, ensure_store_sku_available


MAX_PHOTO_BYTES = 5 * 1024 * 1024
SIZE_KEY, GROUP_KEY = "Ukuran", "Varian"


class VariantGroupError(ValueError):
    pass


def validate_photo(upload):
    if not upload:
        return
    from PIL import Image, UnidentifiedImageError
    if upload.size > MAX_PHOTO_BYTES:
        raise VariantGroupError("Foto varian maksimal 5 MB.")
    try:
        image = Image.open(upload)
        image.verify()
        kind = (image.format or "").upper()
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise VariantGroupError("Foto varian harus gambar PNG, JPG, atau WebP.") from None
    finally:
        upload.seek(0)
    if kind not in {"PNG", "JPEG", "WEBP"}:
        raise VariantGroupError("Foto varian harus gambar PNG, JPG, atau WebP.")


def _code(text):
    return re.sub(r"[^A-Z0-9]+", "", (text or "").upper())[:20]


def clean_sku(text):
    """A SKU as typed: no spaces, upper case, at most 60 characters."""
    return re.sub(r"\s+", "", (text or "")).upper()[:60]


def sku_owner(store_id, sku, *, variant_id=None, product_id=None):
    """Who already uses ``sku`` in the company, as a person reads it ("Zenko X · Black / 41"), or "" when free.
    Case and spaces do not make a SKU different."""
    sku = clean_sku(sku)
    if not store_id or not sku:
        return ""
    variant = ProductVariant.objects.filter(product__store_id=store_id, sku__iexact=sku).exclude(
        pk=variant_id or 0).select_related("product").first()
    if variant is not None:
        return f"{variant.product.name} · {variant.name}"
    product = Product.objects.filter(store_id=store_id, sku__iexact=sku).exclude(pk=product_id or 0).first()
    return f"produk {product.name}" if product is not None else ""


def check_size_skus(store_id, rows, *, ignore=()):
    """``rows`` ``[(size label, SKU as typed, variant id or None)]``: every SKU filled, none typed twice, none used
    elsewhere in the company (``ignore``: variant ids being renamed in the same save). Returns the clean SKUs in order;
    raises ``VariantGroupError`` with the size it is about."""
    seen, clean = {}, []
    for label, typed, variant_id in rows:
        sku = clean_sku(typed)
        if not sku:
            raise VariantGroupError(f"Isi SKU untuk ukuran {label}. Setiap ukuran perlu SKU sendiri, sama seperti di "
                "marketplace, supaya stok dan pesanan tercatat di ukuran yang benar.")
        if sku in seen:
            raise VariantGroupError(f"SKU {sku} diketik untuk ukuran {seen[sku]} dan {label}. Setiap ukuran perlu SKU "
                "yang berbeda.")
        seen[sku] = label
        owner = sku_owner(store_id, sku, variant_id=variant_id)
        if owner and not ProductVariant.objects.filter(pk__in=ignore, sku__iexact=sku).exists():
            raise VariantGroupError(f"SKU {sku} untuk ukuran {label} sudah dipakai {owner}. Pakai SKU lain; "
                "tidak ada yang disimpan.")
        clean.append(sku)
    return clean


def _sku_for(group, size):
    """Only for imports and other automatic callers that give no SKU: SKU induk + varian + size, made unique."""
    stem = "-".join(part for part in (group.product.sku or f"P{group.product_id}", _code(group.name), _code(size))
        if part)[:76]
    candidate, n = stem, 2
    while True:
        try:
            ensure_store_sku_available(group.product.store_id, candidate)
            return candidate
        except ValidationError:
            candidate, n = f"{stem}-{n}", n + 1


def _check_product(product):
    if product.is_digital:
        raise VariantGroupError("Produk digital tidak memakai varian.")
    if ProductUnit.objects.filter(product=product, is_active=True).exists():
        raise VariantGroupError("Produk dengan satuan lain (dus, lusin) tidak bisa punya varian.")
    if not product.variants.exists():
        from django.db.models import Sum
        held = product.inventory_levels.aggregate(total=Sum("on_hand"))["total"] or 0
        if held:
            raise VariantGroupError(f"Produk ini masih punya stok {held} tanpa varian. Stok itu harus pindah ke "
                "ukurannya dulu: pakai Stok & Produk › Gabung jadi varian, atau nolkan lewat Penyesuaian stok.")


def _attributes(group, size):
    return {GROUP_KEY: group.name, **(group.attributes or {}), SIZE_KEY: size}


def _add_sizes(group, sizes, price, skus=None):
    """Make the sizes not there yet. ``skus`` ``{size: SKU}`` is what a person typed: required for every new size and
    used exactly as typed (``check_size_skus``). Without it (imports) the SKU is SKU induk + varian + size."""
    taken = {variant.size for variant in group.sizes.all()}
    sizes = [size for size in sizes if size not in taken]
    typed = None
    if skus is not None:
        typed = dict(zip(sizes, check_size_skus(group.product.store_id,
            [(size, skus.get(size, ""), None) for size in sizes]), strict=True))
    made = []
    for size in sizes:
        variant = ProductVariant(product=group.product, group=group, name=f"{group.name} / {size}"[:160],
            sku=typed[size] if typed is not None else _sku_for(group, size), attributes=_attributes(group, size),
            price=price, stock=0, is_active=True)
        variant.save()
        made.append(variant)
    return made


@transaction.atomic
def create_group(product, *, name, sizes, photo=None, fields=None, price=None, sku="", notes="", size_skus=None):
    """A new varian with its sizes (each a SKU with stock 0). A varian has no SKU of its own: ``sku`` is accepted
    from older callers and ignored. ``size_skus`` ``{size: SKU}`` is what the person typed for each size (the product
    pages always send it); without it each size's SKU is SKU induk + varian + size. Returns the group."""
    product = Product.objects.select_for_update().get(pk=product.pk)
    _check_product(product)
    name = " ".join((name or "").split())[:80]
    if not name:
        raise VariantGroupError("Isi nama varian, mis. Hitam atau Motif Bunga.")
    if not sizes:
        raise VariantGroupError("Isi minimal satu ukuran, mis. 39, 40, 41 (atau “All size”).")
    if product.variant_groups.filter(name__iexact=name).exists():
        raise VariantGroupError(f"Varian “{name}” sudah ada di produk ini.")
    validate_photo(photo)
    position = (product.variant_groups.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    try:
        group = VariantGroup.objects.create(product=product, name=name, sku="", attributes=fields or {},
            notes=(notes or "").strip()[:1000], position=position, **({"image": photo} if photo else {}))
    except IntegrityError:
        raise VariantGroupError(f"Varian “{name}” sudah ada di produk ini.") from None
    _add_sizes(group, sizes, price, size_skus)
    return group
