"""Label barcode produk (2026-12-12, user: "continue" on the product module): price tags / shelf labels for the
ticked products, one per SKU (a product without sizes, or each active size), as many as asked or as many as the
free stock. The barcode is the item's barcode, else its SKU, in Code 128 (`orders/barcodes.py`), which every
retail scanner reads and the invoice form, Beli tunai and the batch already look up (barcode or SKU). Reads only."""
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import Sum

COUNTS = {"1": "1 label per SKU", "stok": "Sebanyak stok"}
RECEIPT_COUNT = "diterima"           # the count a goods receipt's labels print at: one per unit received
MAX_LABELS = 1000
MAX_PER_SKU = 500


@dataclass
class Label:
    name: str
    detail: str
    sku: str
    code: str
    price: Decimal
    stock: int
    copies: int = 1
    key: str = ""                 # v12 / p7: which SKU a number typed on the label page belongs to
    usual: int = 1                # copies the chosen count gives, before a number typed for this SKU
    wanted: int = 1               # the number asked for; copies is less when the page is full


def copies_for(count, stock):
    if count in ("stok", RECEIPT_COUNT):
        return max(int(stock), 0)
    if str(count).isdigit():
        return min(int(count), MAX_PER_SKU)
    return 1


def share(items, count, each=None):
    """``(labels, skipped, cut)``: gives every item its copies. ``each`` = ``{key: copies}`` typed for single SKUs, which
    win over ``count``. ``skipped`` = SKUs with no copies; ``cut`` = True when the total was capped at ``MAX_LABELS``."""
    labels, skipped, total, cut = [], 0, 0, False
    for item in items:
        item.usual = copies_for(count, item.stock)
        item.wanted = wanted = min(each[item.key], MAX_PER_SKU) if each and item.key in each else item.usual
        item.copies = min(wanted, MAX_LABELS - total)
        cut = cut or item.copies < wanted
        skipped += not wanted
        total += item.copies
        if item.copies:
            labels.append(item)
    return labels, skipped, cut


def build(store, ids, *, count="1"):
    return share(items_of(store, ids), count)


def items_of(store, ids):
    """One entry per SKU of the ticked products, copies not decided yet."""
    from apps.catalog.models import InventoryLevel, Product
    ids = [int(pk) for pk in ids if str(pk).isdigit()]
    products = list(Product.objects.filter(store=store, pk__in=ids).prefetch_related("variants").order_by("name"))
    levels = dict(InventoryLevel.objects.filter(product__in=products).values("product").annotate(
        free=Sum("on_hand") - Sum("reserved")).values_list("product", "free"))
    items = []
    for product in products:
        sizes = sorted((v for v in product.variants.all() if v.is_active), key=lambda v: (v.group_id or 0, v.id))
        if sizes:
            items += [Label(product.name, variant.name, variant.sku, variant.barcode or variant.sku,
                variant.effective_price or Decimal(0), variant.stock - variant.reserved, key=f"v{variant.pk}") for variant in sizes]
        else:
            items.append(Label(product.name, "", product.sku, product.barcode or product.sku,
                product.price or Decimal(0), levels.get(product.pk) or 0, key=f"p{product.pk}"))
    return items


def from_receipt(store, receipt_id):
    """``(receipt, items)`` for a goods receipt (Penerimaan barang): one label per unit received of each SKU,
    so every piece that arrived can be tagged before it goes on the shelf (2026-12-17, the warehouse kit: scanner +
    label printer): ``stock`` holds the units received. None when the receipt is not this company's."""
    import uuid

    from apps.accounting.models import GoodsReceipt
    try:
        receipt = GoodsReceipt.objects.filter(store=store, pk=uuid.UUID(str(receipt_id))).first()
    except ValueError:
        return None, []
    if receipt is None:
        return None, []
    merged = {}
    for line in receipt.lines.select_related("product", "variant").order_by("pk"):
        item = line.variant or line.product
        key = ("v", line.variant_id) if line.variant_id else ("p", line.product_id)
        if key not in merged:
            price = (line.variant.effective_price if line.variant_id else line.product.price) or Decimal(0)
            merged[key] = Label(line.product.name, line.variant.name if line.variant_id else "", item.sku,
                item.barcode or item.sku, price, 0, key="".join(map(str, key)))
        merged[key].stock += line.quantity
    return receipt, list(merged.values())
