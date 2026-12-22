"""The product list's search, filters, sort, counts, bulk changes and CSV (2026-12-12, user: "product list &
search"). The view (``orders/views.merchant_entity_list``, section ``products``) parses the query string and calls
these; the rows themselves are drawn by ``orders/views._product_rows``.

Stock here is the back-office figure: a product without variants is its free stock less open stok minus
(``stock_shown``); a product with variants is the free units of its active sizes (``stock - reserved``) less their open stok minus, so a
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
from .product_activity import sold_lines

SOLD_DAYS = 30
STOCK_FILTERS = {"ada": "Ada stok", "habis": "Habis", "minus": "Minus"}
DATA_FILTERS = {"tanpa_hpp": "Belum ada harga pokok", "tanpa_foto": "Tanpa foto", "tanpa_kategori": "Tanpa kategori"}
SORTS = {"": "Terbaru", "nama": "Nama A–Z", "harga_rendah": "Harga terendah", "harga_tinggi": "Harga tertinggi",
    "stok_rendah": "Stok paling sedikit", "terlaris": f"Terlaris {SOLD_DAYS} hari"}
BULK_ACTIONS = {"aktifkan": "Aktifkan", "nonaktifkan": "Nonaktifkan", "kategori": "Pindah kategori",
    "harga": "Ubah harga jual", "barcode": "Buat barcode (yang kosong)"}
PRICE_MODES = {"persen": "Naik / turun %", "rupiah": "Naik / turun Rp", "set": "Jadikan harga"}
ROUNDINGS = {"1": "Tanpa pembulatan", "100": "Bulatkan ke Rp100", "1000": "Bulatkan ke Rp1.000"}
MAX_BULK = 200


class BulkError(ValueError):
    pass


def annotate(rows):
    """Add ``variant_count``, ``stock_all`` (see the module note), ``owes`` (open stok minus), ``sold`` (units
    sold in the last ``SOLD_DAYS`` days, ``product_activity.sold_lines``), ``size_without_cost`` and
    ``no_photo``. Filters and counts read these fields (an ``Exists`` inside an aggregate's filter loses its outer
    reference on PostgreSQL)."""
    from apps.orders.models import OrderItem, StockDeficit
    active = ProductVariant.objects.filter(product=OuterRef("pk"), is_active=True).values("product")
    since = timezone.now() - timedelta(days=SOLD_DAYS)
    sold = (sold_lines(OrderItem.objects.filter(product=OuterRef("pk"), order__created_at__gte=since)).values("product")
        .annotate(n=Sum("quantity")).values("n"))
    owed = StockDeficit.objects.filter(variant__product=OuterRef("pk"), variant__is_active=True,
        released_at__isnull=True).values("variant__product").annotate(n=Sum(F("quantity") - F("covered"))).values("n")
    return annotate_stock_shown(rows).annotate(
        variant_count=Subquery(active.annotate(n=Count("id")).values("n"), output_field=models.IntegerField()),
        variant_stock=Subquery(active.annotate(n=Sum(F("stock") - F("reserved"))).values("n"),
            output_field=models.IntegerField())
            - Coalesce(Subquery(owed, output_field=models.IntegerField()), Value(0)),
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


def new_price(old, mode, amount, step):
    """``old`` changed by ``mode``: ``persen`` (+10 / -15), ``rupiah`` (+5000 / -2000) or ``set``; rounded half up
    to ``step`` rupiah (1, 100 or 1000). None when the result is not above 0."""
    from decimal import ROUND_HALF_UP
    old = Decimal(old or 0)
    value = (old * (1 + amount / 100) if mode == "persen" else old + amount if mode == "rupiah" else amount)
    value = (value / step).quantize(Decimal(1), rounding=ROUND_HALF_UP) * step
    return value if value > 0 else None


def _read_amount(text, mode):
    from decimal import InvalidOperation

    from apps.orders.forms import typed_amount
    raw = str(text or "").strip()
    negative = raw.startswith("-")
    try:
        value = Decimal(typed_amount(raw.lstrip("+-").strip().rstrip("%").strip()))
    except (InvalidOperation, ValueError):
        value = None
    if value is None or value == 0:
        raise BulkError("Isi besar perubahan harga, mis. 10 untuk naik 10%, -5000 untuk turun Rp5.000.")
    if mode == "set" and negative:
        raise BulkError("Harga baru harus lebih dari 0.")
    if mode == "persen" and negative and value >= 100:
        raise BulkError("Harga tidak bisa turun 100% atau lebih.")
    return -value if negative else value


def change_prices(products, mode, amount_text, step_text):
    """New selling prices for the ticked products: each active size's own price (a size that followed the product
    gets its own), and the product's (with sizes: the lowest size price, as the product page keeps it). The books
    are untouched: a selling price is never booked. Refused whole when any price would end at 0 or below."""
    if mode not in PRICE_MODES:
        raise BulkError("Pilih cara mengubah harga.")
    step = Decimal(step_text if step_text in ROUNDINGS else "1")
    amount = _read_amount(amount_text, mode)
    changed = 0
    for product in products.prefetch_related("variants"):
        sizes = [v for v in product.variants.all() if v.is_active]
        if sizes:
            for variant in sizes:
                price = new_price(variant.effective_price, mode, amount, step)
                if price is None:
                    raise BulkError(f"Harga {variant.sku} akan menjadi 0 atau kurang. Tidak ada harga yang diubah.")
                if price != variant.price:
                    variant.price = price
                    variant.save(update_fields=["price"])
                    changed += 1
            lowest = min(v.price for v in sizes)
            if lowest != product.price:
                product.price = lowest
                product.save(update_fields=["price"])
        else:
            price = new_price(product.price, mode, amount, step)
            if price is None:
                raise BulkError(f"Harga {product.sku} akan menjadi 0 atau kurang. Tidak ada harga yang diubah.")
            if price != product.price:
                product.price = price
                product.save(update_fields=["price"])
                changed += 1
    return changed


def bulk(store, ids, action, *, category="", price_mode="", price_amount="", price_round="1", actor=None):
    """Change the ticked products at once: switch on, switch off, move to a category ("-" = none) or change the
    selling price. All or nothing; returns how many changed (for prices: how many SKUs). A product switched off
    keeps its stock, prices and history."""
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
    from .product_history import log_change, snapshot
    with transaction.atomic():
        before = {pk: snapshot(pk) for pk in ids}     # each product's own history says what this change did
        if action == "aktifkan":
            changed = products.filter(is_active=False).update(is_active=True)
        elif action == "nonaktifkan":
            changed = products.filter(is_active=True).update(is_active=False)
        elif action == "harga":
            changed = change_prices(products, price_mode, price_amount, price_round)
        elif action == "barcode":
            from .barcode_numbers import assign
            changed = assign(store, products)
        else:
            changed = products.exclude(category=target).update(category=target)
        audit_log(store, actor, "products.bulk_changed", store, change=BULK_ACTIONS[action],
            category=str(target) if action == "kategori" else "",
            price=f"{PRICE_MODES[price_mode]} {price_amount} ({ROUNDINGS.get(price_round, '')})"
                if action == "harga" else "", products=len(ids), changed=changed)
        for pk, old in before.items():
            log_change(store, actor, pk, old, action="product.bulk_changed")
    return changed


EXPORT_HEAD = ["sku_induk", "sku", "nama", "warna", "ukuran", "kategori", "barcode", "harga jual", "harga pokok",
    "status", "stok tersedia (info)", f"terjual {SOLD_DAYS} hari (info)"]


def csv_response(rows, store):
    """One row per SKU of the filtered list (a product without sizes, or each of its sizes), with the titles Impor
    produk reads: the file can be changed in Excel (harga, harga pokok, nama, kategori, barcode, status) and uploaded
    again. Stock and sales are for reading only: their titles are not import columns, so an upload never moves stock."""
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="produk-{timezone.localdate():%Y%m%d}.csv"'
    response.write("\ufeff")
    w = csv.writer(response, delimiter=";")
    w.writerow(EXPORT_HEAD)

    def n(value):
        return "" if value is None else f"{Decimal(value):.0f}"
    for product in rows:     # the list's queryset: categories and sizes (with their group) already fetched
        category = product.category.path if product.category_id else ""
        variants = list(product.variants.all())
        if not variants:
            w.writerow(["", product.sku, product.name, "", "", category, product.barcode, n(product.price),
                n(product.cost_price), "Aktif" if product.is_active else "Nonaktif", product.stock_all, product.sold])
        for v in variants:
            colour = (v.group.name if v.group_id else "") or (v.attributes or {}).get("Varian", "")
            w.writerow([product.sku, v.sku, product.name, colour, v.size, category, v.barcode, n(v.effective_price),
                n(v.cost_price if v.cost_price is not None else product.cost_price),
                "Aktif" if v.is_active and product.is_active else "Nonaktif", v.stock - v.reserved, ""])
    return response
