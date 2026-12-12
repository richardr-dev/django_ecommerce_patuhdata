"""Flash sale & kampanye marketplace: prepare, guard and review a campaign on Shopee, TikTok Shop, Tokopedia, Lazada
or Blibli, so a big sale day neither sells at a loss nor sells the same units twice.

A campaign (``MarketplaceFlashSale``) is one shop, a window and the items with their campaign price and the units
committed to it (``MarketplaceFlashSaleItem``). Nothing is booked: the orders come in through the usual import or API
and are invoiced, costed and settled like any other sale. What this module adds:

1. **Before** (``check``): each item's campaign price against the marketplace's cut (the Kalkulator harga table plus
   the campaign's extra programme fee, by the product's category), so a price below harga impas shows as Rugi; and
   the quota against free stock, counting every other campaign of the same item whose window overlaps (two shops
   promising the same 50 units is the usual way a flash sale oversells).
2. **During** (``held_for_campaigns``): with "Jaga kuota" on, the quota still unsold is kept off the stock pushed to
   the company's *other* API-connected shops while the campaign runs, so TikTok does not sell the units Shopee's flash
   sale was promised. The campaign's own shop is told the full stock.
3. **After** (``results``): units sold in the window on that shop vs the quota (sell-through), the price actually
   charged, HPP, the estimated cut, profit per item, and the daily pace of the 14 days before for comparison. The
   marketplace's real figures per order are on Laba per pesanan once its income report is imported.

Worked example (``tests/test_flash_sales.py``), non-PKP, cut 10% + campaign fee 5%, PPh 0,5%, no fixed fee:
Kabel HPP 60.000 at flash price 80.000 → 80.000 − 12.000 − 400 − 60.000 = Rp7.600 per unit (9,5%: Tipis under a
20% target); harga impas (60.000) ÷ (1 − 0,005 − 0,15) = 71.006 → Rp71.100. Lampu HPP 30.000 at 32.000 → 32.000 −
4.800 − 160 − 30.000 = −Rp2.960 per unit: Rugi."""
from collections import defaultdict
from dataclasses import replace
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Count, DecimalField, F, Q, Sum
from django.utils import timezone

from . import margin_guard
from .models import MarketplaceFlashSale, MarketplaceFlashSaleItem, MarketplaceHold, SalesChannel

ZERO = Decimal(0)
HUNDRED = Decimal(100)
BASELINE_DAYS = 14       # the pace before the campaign, for comparison
SOON_DAYS = 7            # Beranda warns about campaigns starting within this many days
MAX_ITEMS = 500
STATUS_LABELS = {"upcoming": "Akan datang", "running": "Berjalan", "ended": "Selesai", "cancelled": "Dibatalkan"}
CHECK_LABELS = {"loss": "Rugi", "thin": "Tipis", "nocost": "Tanpa HPP", "ok": "Aman"}


class FlashSaleError(ValueError):
    pass


def status(sale, now=None):
    now = now or timezone.now()
    if sale.cancelled_at:
        return "cancelled"
    if now < sale.starts_at:
        return "upcoming"
    return "running" if now <= sale.ends_at else "ended"


def _shop(store, channel_id):
    channel = SalesChannel.objects.filter(store=store, pk=channel_id).first() if str(channel_id).isdigit() else None
    if channel is None:
        raise FlashSaleError("Pilih toko marketplace untuk kampanye ini.")
    if channel.platform not in margin_guard.PLATFORMS:
        raise FlashSaleError("Kampanye hanya untuk toko marketplace (Shopee, TikTok Shop, Tokopedia, Lazada, Blibli).")
    return channel


def _percent(text):
    text = str(text or "").strip().replace("%", "").replace(",", ".")
    if not text:
        return ZERO
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise FlashSaleError("Biaya program kampanye diisi angka persen, mis. 5 atau 2,5.") from None
    if value < 0 or value >= 100:
        raise FlashSaleError("Biaya program kampanye harus antara 0 dan kurang dari 100%.")
    return value


def _window(starts_at, ends_at):
    if starts_at is None or ends_at is None:
        raise FlashSaleError("Isi waktu mulai dan selesai kampanye.")
    if ends_at <= starts_at:
        raise FlashSaleError("Waktu selesai harus sesudah waktu mulai.")
    if ends_at - starts_at > timedelta(days=62):
        raise FlashSaleError("Satu kampanye paling lama 62 hari; buat kampanye baru untuk periode berikutnya.")


def save(store, *, channel_id, name, starts_at, ends_at, extra_fee_pct="", guard=True, note="", actor=None,
        sale=None):
    """Create a campaign (one already over may be recorded afterwards to see its results), or change ``sale``."""
    channel = _shop(store, channel_id)
    name = (name or "").strip()
    if not name:
        raise FlashSaleError("Beri nama kampanye, mis. \"Flash Sale 12.12\".")
    _window(starts_at, ends_at)
    fee = _percent(extra_fee_pct)
    if sale is not None:
        if status(sale) == "cancelled":
            raise FlashSaleError("Kampanye yang dibatalkan tidak bisa diubah.")
        if sale.channel_id != channel.pk and status(sale) == "running":
            raise FlashSaleError("Toko kampanye yang sedang berjalan tidak bisa diganti.")
    else:
        sale = MarketplaceFlashSale(store=store, created_by=actor)
    sale.channel, sale.name, sale.starts_at, sale.ends_at = channel, name[:120], starts_at, ends_at
    sale.extra_fee_pct, sale.guard_other_channels, sale.note = fee, bool(guard), (note or "").strip()[:300]
    sale.save()
    return sale


def cancel(sale):
    if status(sale) in ("ended", "cancelled"):
        raise FlashSaleError("Kampanye ini sudah selesai atau sudah dibatalkan.")
    sale.cancelled_at = timezone.now()
    sale.save(update_fields=["cancelled_at"])


def _quantity(text, line):
    text = str(text or "").strip().replace(".", "").replace(",", "")
    if not text.isdigit() or int(text) < 1:
        raise FlashSaleError(f"Baris {line}: kuota harus bilangan bulat minimal 1.")
    return int(text)


def parse_items(store, text):
    """``SKU; harga flash sale; kuota`` per line (tab from Excel works too) → ``[(product, variant, price, quota)]``.
    A SKU, variant SKU, barcode or saved alias names the item; a product with sizes is named by its sizes."""
    from apps.catalog.models import ProductVariant
    from apps.tax.invoice_batch import _products

    from .parsing import ChannelImportError, parse_amount
    catalog = _products(store)
    found, seen = [], set()
    for number, raw in enumerate((text or "").splitlines(), 1):
        if not raw.strip():
            continue
        parts = [part.strip() for part in (raw.split("\t") if "\t" in raw else raw.split(";"))]
        if len(parts) < 3:
            raise FlashSaleError(f"Baris {number}: tulis SKU; harga flash sale; kuota.")
        code, price_text, quota_text = parts[:3]
        if number == 1 and code.lower() in ("sku", "kode", "kode barang"):
            continue      # a header row copied from Excel
        item = catalog.get(code.lower())
        if item is None:
            raise FlashSaleError(f"Baris {number}: SKU \"{code}\" tidak ada di katalog.")
        product, variant = (item.product, item) if isinstance(item, ProductVariant) else (item, None)
        if variant is None and product.variants.filter(is_active=True).exists():
            raise FlashSaleError(f"Baris {number}: \"{code}\" punya varian; tulis SKU tiap ukuran yang ikut kampanye.")
        try:
            price = parse_amount(price_text)
        except ChannelImportError:
            raise FlashSaleError(f"Baris {number}: harga \"{price_text}\" tidak terbaca.") from None
        if price <= 0:
            raise FlashSaleError(f"Baris {number}: harga flash sale harus lebih dari 0.")
        key = (product.pk, variant.pk if variant else None)
        if key in seen:
            raise FlashSaleError(f"Baris {number}: SKU \"{code}\" ditulis dua kali.")
        seen.add(key)
        found.append((product, variant, price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            _quantity(quota_text, number)))
    if len(found) > MAX_ITEMS:
        raise FlashSaleError(f"Paling banyak {MAX_ITEMS} barang per kampanye.")
    return found


def set_items(sale, text):
    """Replace the campaign's items with the pasted list (all or nothing). A campaign that already ended may still
    be filled in afterwards, to see its results; a cancelled one is closed."""
    if status(sale) == "cancelled":
        raise FlashSaleError("Barang kampanye yang dibatalkan tidak bisa diubah.")
    rows = parse_items(sale.store, text)
    if not rows:
        raise FlashSaleError("Tempel minimal satu barang: SKU; harga flash sale; kuota.")
    with transaction.atomic():
        sale.items.all().delete()
        MarketplaceFlashSaleItem.objects.bulk_create([MarketplaceFlashSaleItem(flash_sale=sale, product=product,
            variant=variant, normal_price=(variant.effective_price if variant else product.price) or ZERO,
            flash_price=price, quota=quota) for product, variant, price, quota in rows])
    return len(rows)


def items_text(sale):
    """The items as the paste box shows them again."""
    def plain(value):
        text = f"{value:f}"
        return text.rstrip("0").rstrip(".") if "." in text else text
    return "\n".join(f"{item.sku}; {plain(item.flash_price)}; {item.quota}"
        for item in sale.items.select_related("product", "variant"))


def copy(sale, *, name, starts_at, ends_at, channel_id=None, actor=None):
    """A new campaign like ``sale`` (shop, programme fee, Jaga kuota, note and every item with its price and quota)
    in another window, e.g. this month's 12.12 from last month's 11.11. The normal price is today's."""
    with transaction.atomic():
        new = save(sale.store, channel_id=channel_id or sale.channel_id, name=name, starts_at=starts_at,
            ends_at=ends_at, extra_fee_pct=f"{sale.extra_fee_pct:f}", guard=sale.guard_other_channels,
            note=sale.note, actor=actor)
        MarketplaceFlashSaleItem.objects.bulk_create([MarketplaceFlashSaleItem(flash_sale=new,
            product=item.product, variant=item.variant, flash_price=item.flash_price, quota=item.quota,
            normal_price=(item.variant.effective_price if item.variant_id else item.product.price) or ZERO)
            for item in sale.items.select_related("product", "variant")])
    return new


def raise_to_break_even(sale):
    """Every item priced under its harga impas goes up to it (rounded up to Rp100, as the check shows it), so no
    unit sells at a loss. Items without a cost price are left alone. → ``[(item, old price, new price)]``."""
    if status(sale) in ("ended", "cancelled"):
        raise FlashSaleError("Harga kampanye yang sudah selesai atau dibatalkan tidak diubah.")
    changed = []
    with transaction.atomic():
        for row in check(sale)["rows"]:
            item, floor = row["item"], row.get("break_even")
            if row["status"] == "loss" and floor and item.flash_price < floor:
                changed.append((item, item.flash_price, floor))
                item.flash_price = floor
                item.save(update_fields=["flash_price"])
    return changed


def _rates(sale):
    """The shop's Kalkulator harga table with the campaign's extra programme fee added to it."""
    table = margin_guard.rates_for(sale.store, sale.channel.platform)
    return replace(table, service_pct=table.service_pct + sale.extra_fee_pct)


def _free_stock(items):
    """Free units now (less open stok minus) per ``(product id, variant id)``."""
    from apps.catalog.models import Product, annotate_stock_shown
    products = {p.pk: p.stock_shown for p in annotate_stock_shown(Product.objects.filter(
        pk__in={i.product_id for i in items if not i.variant_id}))}
    found = {}
    for item in items:
        found[item.key] = item.variant.available_shown if item.variant_id else products.get(item.product_id, 0)
    return found


def _overlapping(sale):
    """Units other live campaigns (any shop) whose window overlaps this one promised, per item."""
    others = MarketplaceFlashSaleItem.objects.filter(flash_sale__store=sale.store, flash_sale__cancelled_at__isnull=True,
        flash_sale__starts_at__lt=sale.ends_at, flash_sale__ends_at__gt=sale.starts_at).exclude(flash_sale=sale)
    found, names = defaultdict(int), defaultdict(list)
    for row in others.values("product_id", "variant_id", "quota", "flash_sale__name"):
        key = (row["product_id"], row["variant_id"])
        found[key] += row["quota"]
        names[key].append(row["flash_sale__name"])
    return found, names


def check(sale):
    """Every item priced against the shop's cut and its quota against free stock. Returns rows (worst first) and
    totals: potential sales and profit if the whole quota sells."""
    from apps.tax.services import tax_profile
    items = list(sale.items.select_related("product__category", "variant"))
    rates = _rates(sale)
    vat = margin_guard._vat(sale.store, tax_profile(sale.store).is_pkp)
    fees, categories = margin_guard.category_fees(sale.store, sale.channel.platform), margin_guard._store_categories(sale.store)
    free = _free_stock(items)
    shared, shared_names = _overlapping(sale)
    rows, totals = [], {"value": ZERO, "profit": ZERO, "units": 0, "loss": 0, "thin": 0, "nocost": 0, "short": 0}
    order = {"loss": 0, "thin": 1, "nocost": 2, "ok": 3}
    for item in items:
        item_rates = margin_guard.for_product(rates, item.product, fees, categories)
        cost = item.variant.cost_price if item.variant_id and item.variant.cost_price is not None else item.product.cost_price
        row = {"item": item, "cost": cost, "rates": item_rates, "free": free[item.key], "shared": shared.get(item.key, 0),
            "shared_with": shared_names.get(item.key, []), "above_normal": item.normal_price and item.flash_price > item.normal_price,
            "discount_pct": ((item.normal_price - item.flash_price) * HUNDRED / item.normal_price).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
                if item.normal_price else None}
        row["needed"] = item.quota + row["shared"]
        row["short"] = max(row["needed"] - max(row["free"], 0), 0)
        if not cost:
            row.update(status="nocost")
        else:
            q = margin_guard.quote(item.flash_price, cost, item_rates, vat=vat)
            row.update(quote=q, break_even=margin_guard.price_for(cost, item_rates, margin=0, vat=vat),
                total_profit=q["profit"] * item.quota)
            row["status"] = "loss" if q["profit"] < 0 else "thin" if q["margin"] < item_rates.target_pct else "ok"
            totals["profit"] += row["total_profit"]
        row["label"] = CHECK_LABELS[row["status"]]
        totals["value"] += item.flash_price * item.quota
        totals["units"] += item.quota
        totals[row["status"]] = totals.get(row["status"], 0) + 1
        totals["short"] += bool(row["short"])
        rows.append(row)
    rows.sort(key=lambda r: (order[r["status"]], r["quote"]["margin"] if "quote" in r else 0, -r["short"]))
    return {"rows": rows, "totals": totals, "rates": rates, "vat": vat}


def _sold(sale, start, end, items=None):
    """Units, value, cost and orders of the campaign's items sold on its shop from ``start`` to ``end`` (by the
    marketplace's order time), plus units held for orders still in progress (API shops)."""
    from apps.orders.models import OrderItem
    items = items if items is not None else list(sale.items.all())
    keys = {item.key for item in items}
    found = defaultdict(lambda: {"units": 0, "value": ZERO, "cost": ZERO, "orders": 0, "uncosted": 0, "held": 0})
    if not keys:
        return found
    lines = (OrderItem.objects.filter(order__store=sale.store, order__channel_order__channel=sale.channel,
        order__created_at__gte=start, order__created_at__lte=end, product_id__in={k[0] for k in keys})
        .exclude(order__status__in=("cancelled", "refunded"))
        .values("product_id", "variant_id").annotate(units=Sum("quantity"), value=Sum("line_total"),
            cost=Sum(F("unit_cost") * F("quantity"), output_field=DecimalField(max_digits=18, decimal_places=2)), orders=Count("order_id", distinct=True),
            uncosted=Count("id", filter=Q(unit_cost__isnull=True))))
    for row in lines:
        key = (row["product_id"], row["variant_id"])
        if key in keys:
            found[key].update(units=row["units"] or 0, value=row["value"] or ZERO, cost=row["cost"] or ZERO,
                orders=row["orders"], uncosted=row["uncosted"])
    holds = MarketplaceHold.objects.filter(channel=sale.channel, created_at__gte=start, created_at__lte=end
        ).select_related("inventory_level", "variant")
    for hold in holds:
        key = (hold.variant.product_id, hold.variant_id) if hold.variant_id else (
            (hold.inventory_level.product_id, None) if hold.inventory_level_id else None)
        if key in keys:
            found[key]["held"] += hold.quantity
    return found


def results(sale, now=None):
    """What the campaign sold so far (or in all, once ended): per item and in total, worst profit first."""
    from apps.tax.services import tax_profile
    now = now or timezone.now()
    items = list(sale.items.select_related("product__category", "variant"))
    end = min(now, sale.ends_at)
    sold = _sold(sale, sale.starts_at, end, items) if now >= sale.starts_at else {}
    before = _sold(sale, sale.starts_at - timedelta(days=BASELINE_DAYS), sale.starts_at, items)
    hours = max((end - sale.starts_at).total_seconds() / 3600, 0)
    rates = _rates(sale)
    vat = margin_guard._vat(sale.store, tax_profile(sale.store).is_pkp)
    fees, categories = margin_guard.category_fees(sale.store, sale.channel.platform), margin_guard._store_categories(sale.store)
    q = Decimal("0.01")
    rows = []
    totals = {"units": 0, "held": 0, "quota": 0, "value": ZERO, "cost": ZERO, "cut": ZERO, "profit": ZERO,
        "orders": 0, "uncosted": 0}
    for item in items:
        got = sold.get(item.key) or {"units": 0, "value": ZERO, "cost": ZERO, "orders": 0, "uncosted": 0, "held": 0}
        r = margin_guard.for_product(rates, item.product, fees, categories)
        value = Decimal(got["value"])
        dpp = value / (1 + vat) if vat else value
        cut = (value * r.cut_pct / HUNDRED + r.fixed_fee * got["units"]).quantize(q, rounding=ROUND_HALF_UP)
        pph = (dpp * r.pph_pct / HUNDRED).quantize(q, rounding=ROUND_HALF_UP)
        profit = (dpp - cut - pph - got["cost"]).quantize(q, rounding=ROUND_HALF_UP)
        base = before.get(item.key, {}).get("units", 0) if before else 0
        row = {"item": item, "units": got["units"], "held": got["held"], "value": value, "cost": got["cost"],
            "cut": cut + pph, "profit": profit, "orders": got["orders"], "uncosted": got["uncosted"],
            "avg_price": (value / got["units"]).quantize(Decimal(1), rounding=ROUND_HALF_UP) if got["units"] else None,
            "sell_through": int((got["units"] + got["held"]) * 100 / item.quota) if item.quota else 0,
            "per_day_before": (Decimal(base) / BASELINE_DAYS).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP),
            "per_day": (Decimal(got["units"]) * 24 / Decimal(str(hours))).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
                if hours >= 1 else None,
            "margin": (profit * HUNDRED / dpp).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if dpp else None}
        row["bar"] = min(row["sell_through"], 100)
        row["off_price"] = bool(row["avg_price"] and abs(row["avg_price"] - item.flash_price) > 1)
        row["over_quota"] = row["units"] + row["held"] > item.quota
        rows.append(row)
        for name in ("units", "held", "value", "cost", "cut", "profit", "orders", "uncosted"):
            totals[name] += row[name]
        totals["quota"] += item.quota
    totals["sell_through"] = int((totals["units"] + totals["held"]) * 100 / totals["quota"]) if totals["quota"] else 0
    totals["bar"] = min(totals["sell_through"], 100)
    dpp_total = totals["value"] / (1 + vat) if vat else totals["value"]
    totals["margin"] = (totals["profit"] * HUNDRED / dpp_total).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if dpp_total else None
    rows.sort(key=lambda row: (row["profit"], row["item"].id))
    return {"rows": rows, "totals": totals, "end": end, "rates": rates}


def held_for_campaigns(channel, now=None):
    """``{(product id, variant id): units}`` to keep off ``channel``'s pushed stock: the unsold quota of campaigns
    running now on the company's *other* shops with "Jaga kuota" on."""
    now = now or timezone.now()
    held = defaultdict(int)
    running = MarketplaceFlashSale.objects.filter(store_id=channel.store_id, cancelled_at__isnull=True,
        guard_other_channels=True, starts_at__lte=now, ends_at__gte=now).exclude(channel_id=channel.pk)
    for sale in running.select_related("channel", "store"):
        items = list(sale.items.all())
        sold = _sold(sale, sale.starts_at, now, items)
        for item in items:
            got = sold.get(item.key)
            used = (got["units"] + got["held"]) if got else 0
            held[item.key] += max(item.quota - used, 0)
    return held


def pushed_stock(listing, held):
    """What ``push_stock_updates`` tells the shop: free stock less the units held for other shops' campaigns. An
    item switched off in the catalog is 0, so the marketplace stops selling it."""
    if not listing.product.is_active or (listing.variant_id and not listing.variant.is_active):
        return 0
    return max(listing.available_stock - held.get((listing.product_id, listing.variant_id), 0), 0)


def todo_items(store, now=None):
    """Beranda: campaigns starting within ``SOON_DAYS`` or running whose items sell at a loss or whose quota (with
    overlapping campaigns) is more than the free stock."""
    from django.urls import reverse
    now = now or timezone.now()
    items = []
    soon = MarketplaceFlashSale.objects.filter(store=store, cancelled_at__isnull=True, ends_at__gte=now,
        starts_at__lte=now + timedelta(days=SOON_DAYS)).select_related("channel", "store")
    for sale in soon:
        found = check(sale)["totals"]
        url = reverse("merchant-flash-sale", args=[sale.pk])
        if found["loss"]:
            items.append({"count": found["loss"], "label": f"barang kampanye \"{sale.name}\" dijual di bawah harga impas",
                "url": url, "action": "Periksa →", "icon": "alert", "tone": "bad"})
        if found["short"]:
            items.append({"count": found["short"], "label": f"barang kampanye \"{sale.name}\" kuotanya melebihi stok",
                "url": url, "action": "Periksa →", "icon": "alert", "tone": "warn"})
    return items


LATEST_SHOWN = 3


def latest(store, now=None):
    """The Dasbor analisis's campaign card: every campaign running now, else the one that ended last, then the next
    one to come (at most ``LATEST_SHOWN``), each with its results so far and its price check."""
    now = now or timezone.now()
    live = MarketplaceFlashSale.objects.filter(store=store, cancelled_at__isnull=True).select_related("channel",
        "store")
    picked = list(live.filter(starts_at__lte=now, ends_at__gte=now).order_by("ends_at")[:LATEST_SHOWN])
    if not picked:
        picked = list(live.filter(ends_at__lt=now).order_by("-ends_at")[:1])
    picked += list(live.filter(starts_at__gt=now).order_by("starts_at")[:max(LATEST_SHOWN - len(picked), 0)][:1])
    out = []
    for sale in picked:
        state = status(sale, now)
        row = {"sale": sale, "status": state, "status_label": STATUS_LABELS[state]}
        if state == "upcoming":
            row["check"] = check(sale)["totals"]
        else:
            row["totals"] = results(sale, now)["totals"]
        out.append(row)
    return out
