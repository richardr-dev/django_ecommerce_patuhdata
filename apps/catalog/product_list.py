"""The product list's search, filters, sort, counts, bulk changes and CSV (2026-12-12, user: "product list &
search"). The view (``orders/views.merchant_entity_list``, section ``products``) parses the query string and calls
these; the rows themselves are drawn by ``orders/views._product_rows``.

Stock here is the back-office figure: a product without variants is its free stock less open stok minus
(``stock_shown``); a product with variants is the free units of its active sizes (``stock - reserved``), so a
filter never needs a query per row. Stok minus is any open ``StockDeficit`` of the product or one of its sizes."""
import csv
from datetime import timedelta
from decimal import Decimal

from django.db import models, transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone

from .models import Category, Product, ProductImage, ProductVariant, SkuAlias, annotate_stock_shown

SOLD_DAYS = 30
STOCK_FILTERS = {"ada": "Ada stok", "habis": "Habis", "minus": "Minus"}
DATA_FILTERS = {"tanpa_hpp": "Belum ada harga pokok", "tanpa_foto": "Tanpa foto", "tanpa_kategori": "Tanpa kategori"}
SORTS = {"": "Terbaru", "nama": "Nama A–Z", "harga_rendah": "Harga terendah", "harga_tinggi": "Harga tertinggi",
    "stok_rendah": "Stok paling sedikit", "terlaris": f"Terlaris {SOLD_DAYS} hari"}
BULK_ACTIONS = {"aktifkan": "Aktifkan", "nonaktifkan": "Nonaktifkan", "kategori": "Pindah kategori"}
MAX_BULK = 200


class BulkError(ValueError):
    pass


def annotate(rows):
    """Add ``variant_count``, ``stock_all`` (see the module note), ``owes`` (open stok minus), ``sold`` (units
    sold in the last ``SOLD_DAYS`` days, every channel, cancelled orders out), ``size_without_cost`` and
    ``no_photo``. Filters and counts read these fields (an ``Exists`` inside an aggregate's filter loses its outer
    reference on PostgreSQL)."""
    from apps.orders.models import OrderItem, StockDeficit
    active = ProductVariant.objects.filter(product=OuterRef("pk"), is_active=True).values("product")
    since = timezone.now() - timedelta(days=SOLD_DAYS)
    sold = (OrderItem.objects.filter(product=OuterRef("pk"), order__created_at__gte=since)
        .exclude(order__status__in=("cancelled", "refunded", "expired", "payment_failed")).values("product")
        .annotate(n=Sum("quantity")).values("n"))
    return annotate_stock_shown(rows).annotate(
        variant_count=Subquery(active.annotate(n=Count("id")).values("n"), output_field=models.IntegerField()),
        variant_stock=Subquery(active.annotate(n=Sum(F("stock") - F("reserved"))).values("n"),
            output_field=models.IntegerField()),
        stock_all=Coalesce(F("variant_stock"), F("stock_shown"), Value(0)),
        owes=Exists(StockDeficit.objects.filter(Q(product=OuterRef("pk")) | Q(variant__product=OuterRef("pk")),
            released_at__isnull=True)),
        sold=Coalesce(Subquery(sold, output_field=models.IntegerField()), Value(0)),
        size_without_cost=Exists(ProductVariant.objects.filter(product=OuterRef("pk"), is_active=True,
            cost_price__isnull=True)),
        no_photo=~Exists(ProductImage.objects.filter(product=OuterRef("pk"))))


def _descendants(store, category_id):
    ids = {category_id}
    for _ in range(Category.MAX_DEPTH):
        more = set(Category.objects.filter(store=store, parent_id__in=ids).values_list("pk", flat=True)) - ids
        if not more:
            break
        ids |= more
    return ids


def search(rows, store, query):
    """Every word must match the name, the SKU or barcode, a size's SKU, name or barcode, or a saved SKU alias. A
    number alone also finds the product id."""
    words = query.split()
    for word in words:
        aliases = SkuAlias.objects.filter(store=store, alias__icontains=word).values("product")
        found = (Q(name__icontains=word) | Q(sku__icontains=word) | Q(barcode__iexact=word) | Q(brand__icontains=word)
            | Q(pk__in=aliases) | Exists(ProductVariant.objects.filter(Q(sku__icontains=word) |
                Q(name__icontains=word) | Q(barcode__iexact=word), product=OuterRef("pk"))))
        if word.isdigit() and len(words) == 1:
            found |= Q(pk=int(word))
        rows = rows.filter(found)
    return rows


def missing_cost():
    """A product without its own harga pokok, and either without sizes or with an active size that has none."""
    return Q(cost_price__isnull=True) & (Q(variant_count__isnull=True) | Q(size_without_cost=True))


def apply(rows, store, params):
    """``(rows, chosen)``: the annotated queryset narrowed and sorted by ``params`` (q, status, kategori, stok,
    data, urut), and the filters in use."""
    chosen = {key: (params.get(key) or "").strip() for key in ("q", "status", "kategori", "stok", "data", "urut")}
    if chosen["q"]:
        rows = search(rows, store, chosen["q"])
    if chosen["status"] == "aktif":
        rows = rows.filter(is_active=True)
    elif chosen["status"] == "nonaktif":
        rows = rows.filter(is_active=False)
    if chosen["kategori"] == "-":
        rows = rows.filter(category__isnull=True)
    elif chosen["kategori"].isdigit():
        rows = rows.filter(category_id__in=_descendants(store, int(chosen["kategori"])))
    stock = chosen["stok"]
    if stock == "ada":
        rows = rows.filter(stock_all__gt=0, is_digital=False)
    elif stock == "habis":
        rows = rows.filter(stock_all__lte=0, is_digital=False)
    elif stock == "minus":
        rows = rows.filter(Q(owes=True) | Q(stock_all__lt=0))
    data = chosen["data"]
    if data == "tanpa_hpp":
        rows = rows.filter(missing_cost())
    elif data == "tanpa_foto":
        rows = rows.filter(no_photo=True)
    elif data == "tanpa_kategori":
        rows = rows.filter(category__isnull=True)
    order = {"nama": ("name", "id"), "harga_rendah": ("price", "id"), "harga_tinggi": ("-price", "-id"),
        "stok_rendah": ("stock_all", "id"), "terlaris": ("-sold", "-id")}.get(chosen["urut"], ("-id",))
    return rows.order_by(*order), chosen


def counts(store):
    """The tiles, in one query: how many products are active, out of stock, in minus, without a cost price or a
    photo (active ones), and how many are switched off."""
    on = Q(is_active=True)
    rows = annotate(Product.objects.filter(store=store))
    return rows.aggregate(
        active=Count("pk", filter=on), inactive=Count("pk", filter=~on),
        habis=Count("pk", filter=on & Q(stock_all__lte=0, is_digital=False)),
        minus=Count("pk", filter=on & (Q(owes=True) | Q(stock_all__lt=0))),
        tanpa_hpp=Count("pk", filter=on & missing_cost()),
        tanpa_foto=Count("pk", filter=on & Q(no_photo=True)))


def bulk(store, ids, action, *, category="", actor=None):
    """Change the ticked products at once: switch on, switch off, or move to a category ("-" = none). All or
    nothing; returns how many changed. A product switched off keeps its stock, prices and history."""
    from apps.shops.audit import log as audit_log
    if action not in BULK_ACTIONS:
        raise BulkError("Pilih tindakan untuk produk yang ditandai.")
    ids = {int(pk) for pk in ids if str(pk).isdigit()}
    if not ids:
        raise BulkError("Tandai minimal satu produk.")
    if len(ids) > MAX_BULK:
        raise BulkError(f"Paling banyak {MAX_BULK} produk sekaligus.")
    products = Product.objects.filter(store=store, pk__in=ids)
    if products.count() != len(ids):
        raise BulkError("Ada produk yang tidak ditemukan. Muat ulang halaman lalu coba lagi.")
    target = None
    if action == "kategori":
        if category == "-":
            target = None
        elif str(category).isdigit():
            target = Category.objects.filter(store=store, pk=int(category)).first()
            if target is None:
                raise BulkError("Kategori tidak ditemukan.")
        else:
            raise BulkError("Pilih kategori tujuan.")
    with transaction.atomic():
        if action == "aktifkan":
            changed = products.filter(is_active=False).update(is_active=True)
        elif action == "nonaktifkan":
            changed = products.filter(is_active=True).update(is_active=False)
        else:
            changed = products.exclude(category=target).update(category=target)
        audit_log(store, actor, "products.bulk_changed", store, change=BULK_ACTIONS[action],
            category=str(target) if action == "kategori" else "", products=len(ids), changed=changed)
    return changed


def csv_response(rows, store):
    """One row per SKU of the filtered list (a product without sizes, or each of its sizes)."""
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="produk-{timezone.localdate():%Y%m%d}.csv"'
    response.write("﻿")
    w = csv.writer(response, delimiter=";")
    w.writerow(["SKU", "Nama produk", "Varian", "Ukuran", "Kategori", "Barcode", "Harga jual", "Harga pokok", "Stok",
        f"Terjual {SOLD_DAYS} hari", "Status"])

    def n(value):
        return "" if value is None else f"{Decimal(value):.0f}"
    for product in rows:     # the list's queryset: categories and sizes (with their group) already fetched
        category = product.category.path if product.category_id else ""
        variants = list(product.variants.all())
        if not variants:
            w.writerow([product.sku, product.name, "", "", category, product.barcode, n(product.price),
                n(product.cost_price), product.stock_all, product.sold, "Aktif" if product.is_active else "Nonaktif"])
        for v in variants:
            colour = (v.group.name if v.group_id else "") or (v.attributes or {}).get("Varian", "")
            w.writerow([v.sku, product.name, colour, v.size, category, v.barcode, n(v.effective_price),
                n(v.cost_price if v.cost_price is not None else product.cost_price), v.stock - v.reserved, "",
                "Aktif" if v.is_active and product.is_active else "Nonaktif"])
    return response
