"""Gabung jadi varian: fold separate size SKUs (M2601-41-Black, M2601-42-Black) into one product with sizes.

Each source product becomes a variant of one parent (a new product, or an existing one that already has sizes):

- the variant takes the source's SKU, barcode, price, mitra price, weight and **cost**, so HPP and the stock value do
  not change; the source keeps its history (invoices, orders, movements, stock card) under a renamed SKU
  (``<sku>~<id>``), is switched off and points at its variant (``Product.merged_into``);
- the units move warehouse by warehouse as a ``transfer_out`` on the source and a ``transfer_in`` on the variant
  (source ``variant_merge``): the store's stock and Persediaan are unchanged, so no journal entry;
- what reads an item by SKU follows it: marketplace SKU map, channel listings, price lists, reorder rules and bundles
  point at the variant; a mitra's own price moves to the parent when every size had the same one.

Refused, never guessed: products with sizes already, digital, lot-tracked, with a larger unit (dus), with units
reserved, at a mitra, sold short (stok minus), or named on an open purchase order, sales order, surat jalan not yet
invoiced, stock request, stock count or active recurring invoice. Units that come back to a merged product later (a
void of an old invoice) are moved on with ``sweep``; ``leftovers`` lists them and ``controls.merged_products`` warns.
"""
import re
from collections import Counter
from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Sum
from django.utils.text import slugify

from .models import InventoryLevel, Product, ProductVariant, ensure_store_sku_available

LETTER_SIZES = {"XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL", "2XL", "3XL", "4XL", "5XL", "ALLSIZE", "FREESIZE"}
_SPLIT = re.compile(r"([-_/ ])")
_NUMBER_SIZE = re.compile(r"^\d{1,2}(?:[.,]5)?$")
# Copied from the first size onto a new parent: what describes the model rather than one size.
SHARED_FIELDS = ("category", "description", "base_unit", "brand", "material", "image_url", "photo", "length_cm",
    "width_cm", "height_cm", "condition", "model_number", "min_order", "max_order", "country_of_origin",
    "warranty_type", "warranty_months", "shelf_life_days", "bpom_number", "halal_number", "sni_number",
    "dangerous_goods", "insurance_required", "showcase", "video_url", "size_chart_url", "shopee_category",
    "tokopedia_category", "seo_title", "seo_description", "compare_at_price")


class MergeError(ValueError):
    pass


def is_size(token):
    token = (token or "").strip().upper()
    return bool(token) and (token in LETTER_SIZES or bool(_NUMBER_SIZE.match(token)))


def split_sku(sku):
    """``(key, size)``: the SKU with its last size-like part replaced by ``*`` and that part, or ``(None, "")``.
    ``M2601-41-Black`` → ``("M2601-*-Black", "41")``. The first part is never taken as the size (it is the model)."""
    parts = _SPLIT.split((sku or "").strip())
    words = [i for i in range(0, len(parts), 2) if parts[i]]
    for index in reversed(words[1:]):
        if is_size(parts[index]):
            size = parts[index]
            parts[index] = "*"
            return "".join(parts), size.upper()
    return None, ""


def parent_sku_for(key):
    """``M2601-*-BLACK`` → ``M2601-BLACK``: the size and one separator next to it removed."""
    return re.sub(r"[-_/ ]\*|\*[-_/ ]|\*", "", key, count=1)


def strip_size(name, size):
    """The product name without the size as a word (``Sepatu M2601 Black 41`` → ``Sepatu M2601 Black``)."""
    if not size:
        return name.strip()
    cleaned = re.sub(rf"(?i)(?:\b(?:size|ukuran|uk\.?)\s*)?(?<![\w.]){re.escape(size)}(?![\w.])", " ", name)
    return re.sub(r"\s{2,}", " ", cleaned).strip(" -_/,") or name.strip()


def _candidates(store):
    return Product.objects.filter(store=store, is_active=True, merged_into__isnull=True, is_digital=False,
        variants__isnull=True).order_by("sku")


@dataclass
class Group:
    key: str
    parent_sku: str
    parent_name: str
    members: list            # [(product, size)]


def suggest_groups(store, query=""):
    """SKUs that differ only by a size part, two or more per group, largest groups first. ``query`` narrows by SKU
    or name."""
    products = _candidates(store)
    if query:
        products = products.filter(sku__icontains=query) | products.filter(name__icontains=query)
    groups = {}
    for product in products.distinct()[:3000]:
        key, size = split_sku(product.sku)
        if key:
            groups.setdefault(key.upper(), []).append((product, product.size.strip() or size))
    out = []
    for key, members in groups.items():
        if len(members) < 2:
            continue
        members.sort(key=lambda m: _size_order(m[1]))
        first, size = members[0]
        out.append(Group(key, parent_sku_for(split_sku(first.sku)[0]), strip_size(first.name, size), members))
    out.sort(key=lambda g: (-len(g.members), g.key))
    return out


def _size_order(size):
    size = size.upper()
    letters = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "2XL", "XXXL", "3XL", "4XL", "5XL"]
    if size in letters:
        return (1, letters.index(size), size)
    try:
        return (0, float(size.replace(",", ".")), size)
    except ValueError:
        return (2, 0, size)


@dataclass
class Row:
    product: Product
    name: str
    stock: int = 0
    problems: list = field(default_factory=list)


@dataclass
class Plan:
    parent: Product | None
    parent_name: str
    parent_sku: str
    rows: list
    errors: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    @property
    def ok(self):
        return bool(self.rows) and not self.errors and not any(row.problems for row in self.rows)

    @property
    def total_stock(self):
        return sum(row.stock for row in self.rows)


def _shelf(product):
    return InventoryLevel.objects.filter(product=product).aggregate(total=Sum("on_hand", default=0))["total"]


def _problems(product):
    """Why this product cannot become a size now (open documents would act on the old product)."""
    from apps.accounting.models import PurchaseOrder, PurchaseOrderLine, StockCount, StockCountLine
    from apps.orders.models import StockDeficit, StockRequest, StockRequestLine
    from apps.settlements.models import ConsignmentStock
    from apps.tax.models import (
        Delivery,
        DeliveryLine,
        RecurringInvoiceItem,
        SalesOrder,
        SalesOrderLine,
    )
    found = []
    if not product.is_active or product.merged_into_id:
        found.append("sudah digabung atau tidak aktif")
    if product.variants.exists():
        found.append("sudah punya varian")
    if product.is_digital:
        found.append("produk digital tidak punya stok")
    if product.tracks_lots:
        found.append("melacak lot & kedaluwarsa")
    if product.units.filter(is_active=True).exists():
        found.append("punya satuan besar (dus/pak)")
    if InventoryLevel.objects.filter(product=product, reserved__gt=0).exists():
        found.append("ada stok yang sedang dipesan (dicadangkan)")
    if StockDeficit.objects.filter(product=product, covered__lt=F("quantity")).exists():
        found.append("ada stok minus yang belum tertutup")
    if ConsignmentStock.objects.filter(product=product).exclude(quantity=0).exists():
        found.append("ada stok di mitra")
    if PurchaseOrderLine.objects.filter(product=product, po__status__in=(PurchaseOrder.OPEN, PurchaseOrder.PARTIAL),
            received_quantity__lt=F("quantity")).exists():
        found.append("ada di pesanan pembelian yang belum diterima semua")
    if SalesOrderLine.objects.filter(product=product, order__status__in=(SalesOrder.STATUS_NEW,
            SalesOrder.STATUS_OPEN, SalesOrder.STATUS_PARTIAL)).exists():
        found.append("ada di pesanan penjualan yang masih terbuka")
    if DeliveryLine.objects.filter(product=product, delivery__status=Delivery.STATUS_SHIPPED,
            delivery__invoice__isnull=True).exists():
        found.append("ada di surat jalan yang belum diinvoice")
    if StockRequestLine.objects.filter(product=product, request__status__in=(StockRequest.REQUESTED,
            StockRequest.APPROVED, StockRequest.SENT)).exists():
        found.append("ada di permintaan stok yang belum selesai")
    if StockCountLine.objects.filter(product=product, count__status=StockCount.DRAFT).exists():
        found.append("sedang dihitung di stok opname")
    if RecurringInvoiceItem.objects.filter(product=product, recurring__is_active=True).exists():
        found.append("ada di invoice berulang yang aktif")
    return found


def _mode(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    counts = Counter(values)
    top = max(counts.values())
    return min(v for v, n in counts.items() if n == top)


def plan(store, items, *, parent=None, parent_name="", parent_sku=""):
    """What ``merge`` would do with ``items`` (``[(product, size name)]``), writing nothing."""
    from apps.settlements.models import PartnerProductPrice
    parent_name, parent_sku = (parent_name or "").strip()[:160], (parent_sku or "").strip()[:80]
    rows = [Row(product, (name or "").strip()[:160]) for product, name in items]
    result = Plan(parent, parent.name if parent else parent_name, parent.sku if parent else parent_sku, rows)
    if not rows:
        result.errors.append("Pilih minimal satu produk.")
        return result
    if parent is not None:
        if parent.store_id != store.id or not parent.is_active or parent.merged_into_id:
            result.errors.append("Produk induk tidak ditemukan atau tidak aktif.")
        elif any(row.product.pk == parent.pk for row in rows):
            result.errors.append("Produk induk tidak bisa sekaligus menjadi salah satu ukurannya.")
        elif not parent.variants.exists() and _shelf(parent):
            result.errors.append(f"{parent.sku} masih punya stok sendiri. Pilih produk induk baru, lalu gabungkan "
                f"{parent.sku} sebagai salah satu ukuran.")
        elif parent.tracks_lots or parent.units.filter(is_active=True).exists() or parent.is_digital:
            result.errors.append(f"{parent.sku} melacak lot, punya satuan besar atau digital: tidak bisa punya varian.")
    else:
        if not parent_name:
            result.errors.append("Isi nama produk induk.")
        if not parent_sku:
            result.errors.append("Isi SKU produk induk.")
        elif any(row.product.sku.upper() == parent_sku.upper() for row in rows):
            result.errors.append(f"SKU induk {parent_sku} sama dengan SKU salah satu ukuran. Pakai SKU model, "
                "mis. tanpa ukurannya.")
        else:
            try:
                ensure_store_sku_available(store.id, parent_sku)
            except ValidationError:
                result.errors.append(f"SKU {parent_sku} sudah dipakai produk atau varian lain.")
    taken = {v.name.strip().upper() for v in parent.variants.all()} if parent is not None else set()
    seen = set()
    for row in rows:
        if row.product.store_id != store.id:
            raise MergeError("Produk bukan milik perusahaan ini.")
        row.stock = _shelf(row.product)
        row.problems = _problems(row.product)
        key = row.name.upper()
        if not row.name:
            row.problems.append("isi nama ukuran/varian")
        elif key in seen or key in taken:
            row.problems.append(f"nama varian {row.name} dipakai dua kali")
        seen.add(key)
    by_partner = {}
    for price in PartnerProductPrice.objects.filter(product__in=[row.product for row in rows]):
        by_partner.setdefault(price.partner, set()).add(price.price)
    for partner, prices in by_partner.items():
        if len(prices) > 1:
            result.errors.append(f"Harga mitra {partner.name} berbeda antar ukuran. Samakan dulu di Harga mitra, "
                "karena harga khusus mitra berlaku untuk semua ukuran.")
    if any(row.product.wholesale_prices.exists() for row in rows):
        result.notes.append("Harga grosir per produk tidak dipindah; atur lagi di produk induk bila perlu.")
    if result.total_stock:
        result.notes.append(f"{result.total_stock} unit pindah ke variannya di gudang yang sama, dengan harga pokok "
            "yang sama. Nilai persediaan tidak berubah, tidak ada jurnal.")
    result.notes.append("Riwayat (invoice, pesanan, kartu stok) tetap di produk lama dengan SKU berakhiran ~id; "
        "SKU aslinya dipakai varian.")
    return result


def _unique_slug(store, name):
    base = slugify(name)[:45] or "produk"
    slug, n = base, 2
    while Product.objects.filter(store=store, slug=slug).exists():
        slug, n = f"{base}-{n}", n + 1
    return slug


def _new_parent(store, sources, name, sku):
    first = sources[0]
    parent = Product(store=store, name=name, sku=sku, slug=_unique_slug(store, name),
        price=_mode([p.price for p in sources]), cost_price=_mode([p.cost_price for p in sources]),
        ab_shop_price=_mode([p.ab_shop_price for p in sources]), weight_grams=first.weight_grams)
    for name_ in SHARED_FIELDS:
        setattr(parent, name_, getattr(first, name_))
    colors = {p.color for p in sources}
    parent.color = colors.pop() if len(colors) == 1 else ""
    parent.attributes = dict(first.attributes or {})
    parent.save()
    return parent


def move_units(store, source, variant, *, actor=None, quantity=None, cost=None, reason="Dipindah ke varian"):
    """``quantity`` units (all when None) of product ``source`` to ``variant``, warehouse by warehouse in priority
    order, as transfer movements at the same cost (no journal). Used when a stocked product gets variants."""
    return _move_units(store, source, variant, reason, actor, limit=quantity, cost=cost)


def _move_units(store, source, variant, reason, actor, limit=None, cost=None):
    """Every unit of ``source`` (or ``limit`` of them) to ``variant``, warehouse by warehouse. Returns the units
    moved."""
    from apps.orders.inventory import record_movement
    moved = 0
    cost = source.cost_price if cost is None else cost
    for level in InventoryLevel.objects.select_for_update().filter(product=source, on_hand__gt=0).select_related(
            "warehouse").order_by("warehouse__priority", "warehouse_id"):
        if limit is not None and moved >= limit:
            break
        if level.reserved:
            raise MergeError(f"{source.sku}: {level.reserved} unit sedang dicadangkan di {level.warehouse.name}.")
        before = level.on_hand
        quantity = before if limit is None else min(before, limit - moved)
        level.on_hand = before - quantity
        level.save(update_fields=["on_hand", "updated_at"])
        record_movement(store=store, kind="transfer_out", quantity=quantity, reason=reason, inventory_level=level,
            previous_on_hand=before, new_on_hand=level.on_hand, previous_reserved=0, new_reserved=0, actor=actor,
            source_type="variant_merge", source_id=variant.pk, unit_cost=cost)
        held = ProductVariant.objects.select_for_update().get(pk=variant.pk)
        total = held.stock
        held.stock = total + quantity
        held.save(update_fields=["stock"])
        record_movement(store=store, kind="transfer_in", quantity=quantity, reason=reason, variant=held,
            previous_on_hand=total, new_on_hand=held.stock, previous_reserved=held.reserved,
            new_reserved=held.reserved, actor=actor, source_type="variant_merge", source_id=source.pk,
            unit_cost=cost, warehouse=level.warehouse)
        moved += quantity
    return moved


def _repoint(source, parent, variant):
    """What reads an item by SKU now reads the variant."""
    from apps.accounting.models import ReorderRule
    from apps.channels.models import ChannelListing, ChannelSku

    from .models import BundleItem, PriceListItem
    ChannelSku.objects.filter(product=source, variant__isnull=True).update(product=parent, variant=variant)
    ChannelListing.objects.filter(product=source, variant__isnull=True).update(product=parent, variant=variant)
    for item in PriceListItem.objects.filter(product=source, variant__isnull=True):
        if not PriceListItem.objects.filter(price_list=item.price_list, product=parent, variant=variant).exists():
            item.product, item.variant = parent, variant
            item.save(update_fields=["product", "variant"])
    ReorderRule.objects.filter(product=source, variant__isnull=True).update(product=parent, variant=variant)
    BundleItem.objects.filter(product=source, variant__isnull=True).update(product=parent, variant=variant)
    from apps.kitchen.models import Recipe, RecipeLine
    Recipe.objects.filter(product=source, variant__isnull=True).update(product=parent, variant=variant)
    RecipeLine.objects.filter(product=source, variant__isnull=True).update(product=parent, variant=variant)


def _merged_sku(sku, pk):
    suffix = f"~{pk}"
    return sku[:80 - len(suffix)] + suffix


@transaction.atomic
def merge(store, items, *, parent=None, parent_name="", parent_sku="", actor=None):
    """Fold ``items`` (``[(product, size name)]``) into one product with sizes. Returns the parent. All or nothing."""
    from apps.settlements.models import PartnerProductPrice
    from apps.shops.audit import log
    ids = [product.pk for product, _ in items]
    locked = {p.pk: p for p in Product.objects.select_for_update().filter(pk__in=ids, store=store)}
    if len(locked) != len(set(ids)):
        raise MergeError("Produk tidak ditemukan.")
    items = [(locked[product.pk], name) for product, name in items]
    if parent is not None:
        parent = Product.objects.select_for_update().get(pk=parent.pk)
    checked = plan(store, items, parent=parent, parent_name=parent_name, parent_sku=parent_sku)
    if not checked.ok:
        problems = checked.errors + [f"{row.product.sku}: {', '.join(row.problems)}" for row in checked.rows
            if row.problems]
        raise MergeError("; ".join(problems))
    sources = [row.product for row in checked.rows]
    old_skus = {source.pk: source.sku for source in sources}
    # The sources give up their SKU first, so the variants can carry it.
    for source in sources:
        source.sku = _merged_sku(source.sku, source.pk)
        source.save(update_fields=["sku"])
    if parent is None:
        parent = _new_parent(store, sources, checked.parent_name, checked.parent_sku)
    moved = 0
    for row in checked.rows:
        source = row.product
        variant = ProductVariant(product=parent, name=row.name, sku=old_skus[source.pk],
            attributes={"size": row.name}, barcode=source.barcode[:80], cost_price=source.cost_price,
            price=None if source.price == parent.price else source.price,
            ab_shop_price=None if source.ab_shop_price == parent.ab_shop_price else source.ab_shop_price,
            weight_grams=None if source.weight_grams == parent.weight_grams else source.weight_grams)
        variant.save()
        moved += _move_units(store, source, variant, f"Gabung jadi varian {parent.sku} · {row.name}", actor)
        _repoint(source, parent, variant)
        source.is_active, source.merged_into = False, variant
        source.save(update_fields=["is_active", "merged_into"])
        log(store, actor, "product.merged_into_variant", source, sku=old_skus[source.pk], parent=parent.sku,
            variant=row.name, units=row.stock)
    for price in PartnerProductPrice.objects.filter(product__in=sources):
        PartnerProductPrice.objects.get_or_create(partner=price.partner, product=parent,
            defaults={"price": price.price, "notes": price.notes})
    log(store, actor, "product.variants_merged", parent, sizes=len(sources), units=moved,
        skus=", ".join(old_skus.values()))
    return parent


def leftovers(store):
    """``[(merged product, units on its shelf)]``: units that came back to a merged SKU (an old invoice voided)."""
    rows = InventoryLevel.objects.filter(product__store=store, product__merged_into__isnull=False,
        on_hand__gt=0).values("product").annotate(total=Sum("on_hand"))
    products = Product.objects.in_bulk([row["product"] for row in rows])
    return [(products[row["product"]], row["total"]) for row in rows]


@transaction.atomic
def sweep(product, *, actor=None):
    """Move units that came back to a merged product on to its variant. Returns the units moved."""
    product = Product.objects.select_for_update().get(pk=product.pk)
    if product.merged_into_id is None:
        raise MergeError("Produk ini tidak digabung ke varian.")
    variant = product.merged_into
    return _move_units(product.store, product, variant,
        f"Sisa stok ke varian {variant.product.sku} · {variant.name}", actor)
