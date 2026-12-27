"""Tautan pesan: a wholesale customer (reseller, shop, distributor's outlet) orders from their own secret page.

The page (``/p/<token>/``) lists the goods at that customer's prices (their price list, else retail, and harga grosir for
the quantity) and says whether each is in stock, never how many. What they send is an ordinary sales order with status
"Menunggu diterima": it books nothing and holds no stock until someone at the company accepts it
(``sales_orders.accept_order``). From there it is delivered and invoiced like any other. They buy the goods; this is not
consignment, and mitra prices are not used. More than the shelf holds may be ordered: the rest is a backorder."""
import secrets
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Sum
from django.urls import reverse

from apps.catalog.models import InventoryLevel, Product, ProductVariant
from apps.orders.wholesale import form_tiers, quantity_prices
from apps.shops.models import Customer

from .models import SalesOrder
from .pricing import list_prices
from .sales import price_lines
from .sales_orders import SalesOrderError, create_sales_order

MAX_WAITING = 5         # orders one customer may have waiting: a leaked link cannot fill the list
MAX_QUANTITY = 99_999


class OrderLinkError(ValueError):
    pass


def offered(store):
    """The company's plan includes sales orders."""
    from apps.billing.modules import allows
    return allows(store, reverse("merchant-sales-orders"))


def open_link(customer):
    """A new key; an older link stops working."""
    if customer.status != Customer.STATUS_ACTIVE:
        raise OrderLinkError("Hanya pelanggan aktif yang bisa memakai tautan pesan.")
    customer.order_token = secrets.token_urlsafe(24)
    customer.save(update_fields=["order_token"])
    return customer.order_token


def close_link(customer):
    customer.order_token = ""
    customer.save(update_fields=["order_token"])


def customer_for(token):
    if len(token) < 20:
        return None
    return Customer.objects.select_related("store", "price_list").filter(order_token=token,
        status=Customer.STATUS_ACTIVE).first()


def takes_orders(store):
    from apps.shops.availability import is_lapsed
    return offered(store) and not is_lapsed(store)


def items(customer):
    """What the customer may order, by name: ``{"key", "product", "variant", "name", "sku", "unit", "price", "tiers",
    "ready"}``. Goods without a price and digital goods are left out."""
    store = customer.store
    listed = list_prices(customer.price_list) if customer.price_list_id else {}
    free = dict(InventoryLevel.objects.filter(product__store=store, warehouse__store=store, warehouse__is_active=True)
        .values_list("product_id").annotate(n=Sum(F("on_hand") - F("reserved"))))
    sizes = {}
    for variant in ProductVariant.objects.filter(product__store=store, is_active=True).order_by("name"):
        sizes.setdefault(variant.product_id, []).append(variant)
    found = []

    def add(product, variant, key, ready):
        retail = variant.effective_price if variant else product.price
        price = listed.get(key, retail)
        if not price or price <= 0:
            return
        found.append({"key": key, "product": product, "variant": variant, "ready": ready,
            "name": f"{product.name} / {variant.name}" if variant else product.name,
            "sku": variant.sku if variant else product.sku, "unit": product.base_unit, "price": price,
            "tiers": [(units, tier) for units, tier in form_tiers(product, variant) if tier < price]})

    for product in Product.objects.filter(store=store, is_active=True, is_digital=False).prefetch_related(
            "wholesale_prices").order_by("name", "pk"):
        if product.pk not in sizes:     # a product without a stock level is not counted: always ready
            add(product, None, str(product.pk), free.get(product.pk, 1) > 0)
        for variant in sizes.get(product.pk, []):
            variant.product = product
            add(product, variant, f"v{variant.pk}", variant.stock - variant.reserved > 0)
    return found


def basket(customer, quantities):
    """``{key: typed quantity}`` as priced order lines. Prices come from the server only."""
    lines = []
    for item in items(customer):
        typed = str(quantities.get(item["key"]) or "").strip()
        if not typed or typed.strip("0") == "" and typed.isdecimal():
            continue
        if not typed.isdecimal() or int(typed) > MAX_QUANTITY:
            raise OrderLinkError(f"{item['name']}: isi jumlah dengan angka bulat, paling banyak {MAX_QUANTITY}.")
        lines.append({"key": item["key"], "ready": item["ready"], "sku": item["sku"], "product": item["product"],
            "variant": item["variant"], "qty": int(typed), "unit_price": Decimal(item["price"])})
    if not lines:
        raise OrderLinkError("Isi jumlah minimal satu barang.")
    quantity_prices(lines, lambda line: True)
    for line in lines:
        line["amount"] = line["unit_price"] * line["qty"]
        line["name"] = f"{line['product'].name} / {line['variant'].name}" if line["variant"] else line["product"].name
    return lines


def totals(store, lines):
    subtotal, tax, total = price_lines([{**line, "discount": Decimal(0)} for line in lines], store=store)
    return {"subtotal": subtotal, "tax": tax, "total": total}


@transaction.atomic
def place(customer, quantities, *, seen_total, notes="", expected_on=None):
    """The customer sends the basket. ``seen_total`` is the total they were shown: when a price changed since, nothing
    is ordered and they look again."""
    Customer.objects.select_for_update().get(pk=customer.pk)       # two sends at once count each other
    store = customer.store
    if not takes_orders(store):
        raise OrderLinkError("Penjual sedang tidak menerima pesanan lewat tautan ini.")
    if SalesOrder.objects.filter(customer=customer, status=SalesOrder.STATUS_NEW).count() >= MAX_WAITING:
        raise OrderLinkError(f"Anda masih punya {MAX_WAITING} pesanan yang menunggu diterima. Hubungi penjual dulu.")
    lines = basket(customer, quantities)
    if str(totals(store, lines)["total"]) != str(seen_total):
        raise OrderLinkError("Harga baru saja berubah. Periksa lagi pesanan Anda, lalu kirim.")
    try:
        return create_sales_order(store, lines=[{"product": line["product"], "variant": line["variant"],
            "qty": line["qty"], "unit_price": line["unit_price"]} for line in lines], customer=customer,
            buyer_name=customer.name, company_name=customer.company_name, buyer_npwp=customer.npwp,
            phone=customer.phone, address=customer.address, notes=notes.strip()[:500], expected_on=expected_on,
            via_link=True)
    except SalesOrderError as error:
        raise OrderLinkError(str(error)) from None
