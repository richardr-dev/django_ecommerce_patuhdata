"""Varian with sizes: one varian (a colour, a motif, a model) has one photo, its own fields and many sizes.

Each size is an ordinary ``ProductVariant`` with its own SKU, price and stock, so stock per warehouse, invoices,
marketplace SKU mapping and the books keep working on the size. The ``VariantGroup`` only describes the sizes and
shows them together. A size is named "<varian> / <size>" (e.g. "Hitam / 41") and carries
``{"Varian": "Hitam", <the varian's fields>..., "Ukuran": "41"}`` as its attributes.

A new size starts with stock 0: quantities come in through Kelola stok, a receipt or Penyesuaian stok (never by
writing the stock here)."""
import re

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError

from .models import Product, ProductUnit, ProductVariant, VariantGroup, ensure_store_sku_available

MAX_SIZES = 40
MAX_PHOTO_BYTES = 5 * 1024 * 1024
SIZE_KEY, GROUP_KEY = "Ukuran", "Varian"


class VariantGroupError(ValueError):
    pass


def parse_sizes(text):
    """"39, 40, 41", a range "39-50", or one per line → ["39", "40", ...] (trimmed, upper case, no repeats)."""
    found = []
    for part in re.split(r"[,;\n]+", text or ""):
        size = " ".join(part.split()).upper()[:20]
        span = re.fullmatch(r"(\d{1,3})\s*-\s*(\d{1,3})", size)
        if span and int(span.group(1)) < int(span.group(2)):   # "39-50": every size from 39 to 50
            start, end = int(span.group(1)), int(span.group(2))
            if end - start + 1 > MAX_SIZES:
                raise VariantGroupError(f"Maksimal {MAX_SIZES} ukuran sekaligus.")
            found += [str(n) for n in range(start, end + 1) if str(n) not in found]
            continue
        if size and size not in found:
            found.append(size)
    if len(found) > MAX_SIZES:
        raise VariantGroupError(f"Maksimal {MAX_SIZES} ukuran sekaligus.")
    return found


def parse_fields(text):
    """"Warna: Hitam" lines → {"Warna": "Hitam"}. A line without a colon is refused with its text."""
    found = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        name, sep, value = line.partition(":")
        if not sep or not name.strip():
            raise VariantGroupError(f"Atribut “{line.strip()[:40]}” perlu ditulis Nama: Nilai, mis. Warna: Hitam.")
        key = name.strip()[:40]
        if key in {SIZE_KEY, GROUP_KEY}:
            raise VariantGroupError(f"“{key}” sudah diisi otomatis; pakai nama atribut lain.")
        found[key] = value.strip()[:80]
    return found


def fields_text(attributes):
    return "\n".join(f"{k}: {v}" for k, v in (attributes or {}).items())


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


def suggested_sku(product, group_name):
    """The varian's SKU when none is typed: the product's SKU and the varian's name (M3601 + Black → M3601-BLACK)."""
    base = product.sku or _code(product.name) or f"P{product.pk}"
    return "-".join(part for part in (base, _code(group_name)) if part)[:60]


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
    """Only for imports and other automatic callers that give no SKU: varian SKU + size, made unique."""
    stem = "-".join(part for part in (group.sku, _code(size)) if part)[:76]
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
    used exactly as typed (``check_size_skus``). Without it (imports) the SKU is the varian SKU plus the size."""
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
    """A new varian with its sizes (each a SKU with stock 0). ``sku`` is the varian's own SKU (default: the
    product's SKU and the name). ``size_skus`` ``{size: SKU}`` is what the person typed for each size (the product
    pages always send it); without it each size's SKU is the varian SKU plus the size. Returns the group."""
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
    sku = clean_sku(sku) or suggested_sku(product, name)
    _check_group_sku(product, sku)
    position = (product.variant_groups.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    try:
        group = VariantGroup.objects.create(product=product, name=name, sku=sku, attributes=fields or {},
            notes=(notes or "").strip()[:1000], position=position, **({"image": photo} if photo else {}))
    except IntegrityError:
        raise VariantGroupError(f"Varian “{name}” sudah ada di produk ini.") from None
    _add_sizes(group, sizes, price, size_skus)
    return group


def _check_group_sku(product, sku, exclude=None):
    """A varian SKU is unique in the product and is not another product's or size's SKU in the company."""
    others = product.variant_groups.filter(sku__iexact=sku)
    if exclude is not None:
        others = others.exclude(pk=exclude.pk)
    if others.exists():
        raise VariantGroupError(f"SKU varian {sku} sudah dipakai varian lain produk ini.")
    try:
        ensure_store_sku_available(product.store_id, sku)
    except ValidationError:
        raise VariantGroupError(f"SKU varian {sku} sudah dipakai produk atau ukuran lain di perusahaan ini.") from None


def require_sku(sku):
    """The page never invents a varian SKU (user decision 2026-11-30): the person types it."""
    if not clean_sku(sku):
        raise VariantGroupError("Isi SKU varian, mis. M3601-BLK.")


@transaction.atomic
def update_group(group, *, name=None, photo=None, remove_photo=False, fields=None, add_sizes=(), price=None,
        sku=None, notes=None, size_skus=None, size_prices=None, new_size_skus=None):
    """Rename, change the SKU, photo, fields or notes, add sizes, and/or change a size's SKU (``size_skus``:
    ``{variant id: new SKU}``). The sizes' names and attributes follow; their SKUs change only when typed, so
    marketplace mappings keep working."""
    group = VariantGroup.objects.select_for_update().select_related("product").get(pk=group.pk)
    if sku is not None:
        sku = clean_sku(sku) or suggested_sku(group.product, name or group.name)
        _check_group_sku(group.product, sku, exclude=group)
        group.sku = sku
    if notes is not None:
        group.notes = notes.strip()[:1000]
    if name is not None:
        name = " ".join(name.split())[:80]
        if not name:
            raise VariantGroupError("Nama varian tidak boleh kosong.")
        if group.product.variant_groups.filter(name__iexact=name).exclude(pk=group.pk).exists():
            raise VariantGroupError(f"Varian “{name}” sudah ada di produk ini.")
        group.name = name
    if fields is not None:
        group.attributes = fields
    if photo:
        validate_photo(photo)
        group.image = photo
    elif remove_photo:
        group.image = ""
    group.save()
    for variant in group.sizes.all():
        size = variant.size or variant.name.split("/")[-1].strip()
        variant.name = f"{group.name} / {size}"[:160]
        variant.attributes = _attributes(group, size)
        variant.save(update_fields=["name", "attributes"])
    for variant_id, size_price in (size_prices or {}).items():   # empty: the product's price
        group.sizes.filter(pk=variant_id).update(price=size_price)
    sizes = {variant.pk: variant for variant in group.sizes.all()}
    changes = [(sizes[variant_id], typed) for variant_id, typed in (size_skus or {}).items()
        if variant_id in sizes and clean_sku(typed) != sizes[variant_id].sku]
    if changes:   # all of this varian's sizes as they will be, so a swap or a repeat is caught before anything moves
        final = {variant.pk: (variant.size or variant.name, variant.sku, variant.pk) for variant in sizes.values()}
        for variant, typed in changes:
            final[variant.pk] = (variant.size or variant.name, typed, variant.pk)
        clean = dict(zip(final, check_size_skus(group.product.store_id, list(final.values()), ignore=list(sizes)),
            strict=True))
        for variant, _typed in changes:   # through a free placeholder first, so two sizes may swap SKUs
            ProductVariant.objects.filter(pk=variant.pk).update(sku=f"~{variant.pk}")
        for variant, _typed in changes:
            variant.sku = clean[variant.pk]
            variant.save()
    if add_sizes:
        _check_product(group.product)
        _add_sizes(group, add_sizes, price, new_size_skus)
    return group


@transaction.atomic
def delete_group(group):
    """Remove a varian and its sizes. Refused while a size holds stock; a size with history is switched off
    instead of deleted (its invoices and movements stay), and the varian is kept for it."""
    group = VariantGroup.objects.select_for_update().get(pk=group.pk)
    held = [v.name for v in group.sizes.all() if v.stock or v.reserved]
    if held:
        raise VariantGroupError("Masih ada stok di " + ", ".join(held[:5]) + ". Nolkan dulu lewat Penyesuaian "
            "stok atau pindahkan, lalu hapus variannya.")
    kept = 0
    for variant in list(group.sizes.all()):
        try:
            with transaction.atomic():
                variant.delete()
        except ProtectedError:
            ProductVariant.objects.filter(pk=variant.pk).update(is_active=False)
            kept += 1
    if kept:
        return kept
    group.delete()
    return 0
