"""Marketplace sales recorded without taking their stock, and taking it afterwards.

A finished order is a sale that already happened, so ``services.import_orders`` records it even when its SKU is unknown
or the shelf is short, and says so on ``ChannelOrder.attention``. Once the SKU is mapped or the goods were received, a
person takes the stock here: every line leaves the shelf at today's cost and the sale is booked again on its own date
with that cost as HPP, so the shelf, Persediaan and HPP move together. An item counted or adjusted since the import may
already be right without it: the row says so, is not ticked, and the person decides ("Tandai beres" changes no stock)."""
from collections import namedtuple

from django.db import transaction
from django.db.models import Max

from apps.accounting.ledger import repost_payment
from apps.orders.inventory import commit_order_inventory
from apps.orders.models import InventoryMovement, Order

from .models import ChannelOrder, UnmappedSku

MARK = "stok belum dikurangi"
NOT_SALES = ("cancelled", "returned", "refunded", "expired", "payment_failed", "pending")
SHOWN = 100
Row = namedtuple("Row", "channel_order order number items problem recounted")


class LateStockError(ValueError):
    pass


def waiting(store):
    """The marketplace orders whose stock was never taken, newest first."""
    return (ChannelOrder.objects.filter(channel__store=store, attention__icontains=MARK)
        .exclude(order__status__in=NOT_SALES).exclude(order__order_type="opening")
        .select_related("order", "channel").prefetch_related("order__items__product__variants", "order__items__variant")
        .order_by("-order__created_at", "-pk"))


def _problem(order, unknown):
    """Why this order cannot take its stock yet, or ""."""
    from apps.tax.models import CreditNote
    items = list(order.items.all())
    if not items:
        return "Pesanan ini tidak punya barang."
    for item in items:
        if item.product_id in unknown:
            return f"SKU {item.sku or item.name} belum dipetakan."
        if item.variant_id is None and any(v.is_active for v in item.product.variants.all()):
            return f"{item.product.name} punya ukuran atau warna: petakan ke SKU ukurannya."
        if (item.variant.cost_price if item.variant_id else None) is None and item.product.cost_price is None:
            return f"Harga pokok {item.product.name} belum diisi."
    if CreditNote.objects.filter(invoice__order=order).exclude(status=CreditNote.STATUS_VOID).exists():
        return "Sudah ada nota kredit. Betulkan jumlahnya lewat Penyesuaian stok."
    return ""


def _unknown(store):
    return set(UnmappedSku.objects.filter(store=store, resolved=False, placeholder__isnull=False).values_list(
        "placeholder_id", flat=True))


def rows(store):
    """What the page lists: ``Row`` for the newest ``SHOWN`` waiting orders."""
    orders = list(waiting(store)[:SHOWN])
    unknown = _unknown(store)
    counted = InventoryMovement.objects.filter(store=store, kind__in=("adjust", "opname"), order_item__isnull=True)
    items = [item for co in orders for item in co.order.items.all()]
    by_variant = dict(counted.filter(variant__in={i.variant_id for i in items if i.variant_id}).values_list(
        "variant_id").annotate(last=Max("created_at")))
    by_product = dict(counted.filter(inventory_level__product__in={i.product_id for i in items if not i.variant_id})
        .values_list("inventory_level__product_id").annotate(last=Max("created_at")))
    found = []
    for co in orders:
        lines = list(co.order.items.all())
        last = [by_variant.get(i.variant_id) if i.variant_id else by_product.get(i.product_id) for i in lines]
        found.append(Row(co, co.order, co.external_order_id, lines, _problem(co.order, unknown),
            any(when and when > co.imported_at for when in last)))
    return found


@transaction.atomic
def take(channel_order, *, actor=None):
    """Take the stock of one waiting order and book its HPP on the sale's own date. Raises ``LateStockError``."""
    from .services import ChannelImportError, _reserve
    order = Order.objects.select_for_update().get(pk=channel_order.order_id)
    fresh = waiting(order.store).filter(pk=channel_order.pk).first()
    if fresh is None:
        raise LateStockError("Stok pesanan ini sudah diurus.")
    problem = _problem(fresh.order, _unknown(order.store))
    if problem:
        raise LateStockError(problem)
    items = list(order.items.select_for_update(of=("self",)).select_related("product__store", "variant"))
    if InventoryMovement.objects.filter(order_item__in=items).exists():
        raise LateStockError("Sebagian stok pesanan ini sudah bergerak. Betulkan lewat Penyesuaian stok.")
    try:
        for item in items:
            # The goods leave at what they cost now; the figure of the first booking (or none) no longer counts.
            item.unit_cost = None
            item.save(update_fields=["unit_cost"])
            _reserve(item, item.product, item.variant, item.quantity)
        commit_order_inventory(order, actor=actor)
    except ChannelImportError as error:
        raise LateStockError(f"{error} Tambah stoknya dulu.") from error
    for payment in order.payment_transactions.filter(kind="payment", status="succeeded"):
        repost_payment(payment, memo=f"Koreksi HPP penjualan #{str(order.pk)[:8]}: stok baru dikurangi", actor=actor)
    _done(channel_order, actor, "channel.stock_taken", "Stok dan HPP pesanan ini sudah dicatat")
    return order


@transaction.atomic
def dismiss(channel_order, *, actor=None):
    """The shelf is already right (it was counted since): take the order off the list and change nothing else."""
    if not waiting(channel_order.channel.store).filter(pk=channel_order.pk).exists():
        raise LateStockError("Stok pesanan ini sudah diurus.")
    _done(channel_order, actor, "channel.stock_dismissed", "Ditandai beres: stok dan HPP tidak diubah")


def _done(channel_order, actor, action, note):
    from apps.orders.models import OrderStatusEvent
    from apps.shops.audit import log
    ChannelOrder.objects.filter(pk=channel_order.pk).update(attention="")
    order = channel_order.order
    OrderStatusEvent.objects.create(order=order, status=Order.objects.values_list("status", flat=True).get(pk=order.pk),
        note=note)
    log(channel_order.channel.store, actor, action, channel_order, order=channel_order.external_order_id)
