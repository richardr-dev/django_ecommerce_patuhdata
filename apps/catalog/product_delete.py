"""Hapus produk (2026-12-12, user: "continue the implementation"): a product typed by mistake (a duplicate, a wrong
SKU) is deleted, which frees its SKU; one with any history is never deleted, only switched off. "No history" is
decided by Django's own delete collector, so a relation added later blocks by default: everything the delete would
remove or blank must be the product's own set-up (sizes, photos, prices, aliases, listings, empty stock rows); a sale,
a stock movement, a lot, a review or anything else names itself in the refusal."""
from django.db import transaction
from django.db.models.deletion import Collector, ProtectedError, RestrictedError

# Rows that are only the product's own set-up and go with it.
DISPOSABLE = {"catalog.Product", "catalog.ProductVariant", "catalog.VariantGroup", "catalog.ProductImage",
    "catalog.InventoryLevel", "catalog.VariantStock", "catalog.WholesalePrice", "catalog.PriceListItem",
    "catalog.ProductUnit", "catalog.SkuAlias", "catalog.WishlistItem", "catalog.FlashSaleProduct",
    "channels.ChannelListing", "settlements.PartnerProductPrice", "orders.MobileCartItem", "orders.JourneyEvent"}


# What a blocker is called on screen (other models: their own verbose name).
NAMES = {"orders.OrderItem": "penjualan", "orders.InventoryMovement": "mutasi stok", "orders.StockDeficit": "stok minus",
    "orders.StockLot": "lot", "orders.StockLotMove": "lot", "catalog.ProductReview": "ulasan pembeli",
    "orders.ReturnRequest": "retur", "catalog.Product": "produk lain yang digabung ke variannya",
    "catalog.StockCountLine": "stok opname", "accounting.StockAdjustmentLine": "penyesuaian stok"}


class DeleteRefused(Exception):
    pass


def _name(model):
    return NAMES.get(model._meta.label) or str(model._meta.verbose_name_plural or model._meta.verbose_name).lower()


def blockers(product):
    """What stops ``product`` from being deleted, as readable names ([] = it may go)."""
    from .models import InventoryLevel, VariantStock
    found = set()
    if InventoryLevel.objects.filter(product=product).exclude(on_hand=0, reserved=0).exists() or \
            VariantStock.objects.filter(variant__product=product).exclude(on_hand=0).exists() or \
            product.variants.exclude(stock=0, reserved=0).exists():
        found.add("stok yang masih ada")
    collector = Collector(using="default")
    try:
        collector.collect([product])
    except (ProtectedError, RestrictedError) as error:
        objects = getattr(error, "protected_objects", None) or getattr(error, "restricted_objects", None) or []
        found |= {_name(type(obj)) for obj in objects}
        return sorted(found)
    for model, rows in collector.data.items():
        if model._meta.label not in DISPOSABLE and rows:
            found.add(_name(model))
    for queryset in collector.fast_deletes:
        if queryset.model._meta.label not in DISPOSABLE and queryset.exists():
            found.add(_name(queryset.model))
    for (field, _value), batches in collector.field_updates.items():
        if field.model._meta.label not in DISPOSABLE and any(
                batch.exists() if hasattr(batch, "exists") else len(batch) for batch in batches):
            found.add(_name(field.model))
    return sorted(found)


def delete(store, product, *, actor=None):
    """Delete ``product`` when it has no history; ``DeleteRefused`` with the reason otherwise."""
    from apps.shops.audit import log
    with transaction.atomic():
        found = blockers(product)
        if found:
            raise DeleteRefused(f"{product.name} tidak bisa dihapus karena sudah punya riwayat ({', '.join(found)}). "
                "Nonaktifkan saja: riwayatnya tetap utuh dan produk tidak muncul lagi untuk dijual.")
        label = f"{product.name} ({product.sku})"
        log(store, actor, "products.deleted", product, label=label,
            skus=", ".join([product.sku] + [v.sku for v in product.variants.all()]))
        product.delete()
    return label
