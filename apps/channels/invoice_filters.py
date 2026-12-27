"""One filter for the sales invoice list and everything exported from it.

The list page, its CSV, Excel and PDF exports all read the same query parameters through
``apply_filters``, so what you see is what you export. Parameters (all optional):

  q          invoice no., order ref, buyer name, phone, or product name / SKU
  channel    one or more sales channels (shopee, tokopedia, web…; repeat the parameter)
  jenis      mitra: sold to or through a mitra · non: every other sale (combine with channel:
             Shopee mitra vs Shopee non-mitra)
  mitra      one or more mitra ids
  asal       where it was sold, one or more of the boxes on Invoice penjualan: sendiri (own shops), mitra, or one
             marketplace of either: sendiri:shopee, mitra:shopee, mitra:tokopedia...
  inv        invoice tab: awaiting, overdue, paid, draft, void, none
  status     order status
  range      today | 7d | 30d | month | lastmonth | year | lastyear
  date_from, date_to   a custom range (wins over ``range``)
  month      YYYY-MM (older links)
  min_total, max_total  order total in rupiah
  crm        yes: buyer is in the CRM · no: not yet
  due        overdue: only invoices past their due date
  sort       newest (default) | oldest | total_desc | total_asc | due

The date is the invoice date, or the order date while the order has no invoice."""
import datetime
import re
from decimal import Decimal, InvalidOperation

from django.db.models import Case, CharField, Count, Exists, F, OuterRef, Q, Value, When
from django.db.models.functions import Concat

from apps.orders.models import Order, OrderItem
from apps.shops.currency import angka
from apps.shops.dates import parse_date
from apps.tax.models import Invoice
from apps.tax.services import NOT_INVOICED

PRESETS = [("today", "Hari ini"), ("7d", "7 hari"), ("30d", "30 hari"), ("month", "Bulan ini"),
    ("lastmonth", "Bulan lalu"), ("year", "Tahun ini"), ("lastyear", "Tahun lalu")]
MONTHS = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")
TABS = [
    ("", "Semua", None),
    ("draft", "Draft", Q(invoice__status=Invoice.STATUS_DRAFT)),
    ("awaiting", "Belum dibayar",Q(invoice__status__in=[Invoice.STATUS_ISSUED,
        Invoice.STATUS_PARTIAL, Invoice.STATUS_OVERDUE])),
    ("overdue", "Jatuh tempo", Q(invoice__status=Invoice.STATUS_OVERDUE)),
    ("paid", "Lunas", Q(invoice__status=Invoice.STATUS_PAID)),
    ("void", "Dibatalkan", Q(invoice__status=Invoice.STATUS_VOID)),
    ("none", "Belum diterbitkan", Q(invoice__isnull=True) & ~Q(status__in=NOT_INVOICED)),
]
# Every query parameter this filter owns, so a link or a form can carry or clear them.
KEYS = ("q", "channel", "jenis", "asal", "mitra", "inv", "status", "range", "date_from", "date_to", "month", "min_total",
    "max_total", "crm", "sort")
MITRA_KINDS = {"mitra": "Ke mitra", "non": "Bukan mitra"}
SELLERS = {"sendiri": "Toko sendiri", "mitra": "Mitra"}
SOLD_ON = Order.SOLD_ON
ALWAYS_SHOWN = ("shopee", "tokopedia", "tiktok_shop", "manual")
VIA_MITRA = Q(consignment_partner__isnull=False) | Q(channel="abshop")
SORTS = [("newest", "Terbaru"), ("oldest", "Terlama"), ("total_desc", "Total terbesar"),
    ("total_asc", "Total terkecil"), ("due", "Jatuh tempo terdekat")]


def values(params, key):
    """Every value of a parameter: repeated (?channel=a&channel=b) or comma separated."""
    raw = params.getlist(key) if hasattr(params, "getlist") else [params.get(key) or ""]
    found = []
    for item in raw:
        found += [part.strip() for part in str(item or "").split(",") if part.strip()]
    return found


def _sold_on(code):
    """A mitra's sale has channel "abshop" and its marketplace in ``ab_shop_source``."""
    condition = Q(channel=code) | Q(channel="abshop", ab_shop_source=code)
    return condition | Q(channel="abshop", ab_shop_source="") if code == "manual" else condition


def place(prefix=""):
    """An expression for where an order was sold: ``shopee`` in the own shop, ``mitra:shopee`` through a mitra.
    ``prefix`` is the path to the order (``order__``). A mitra's sale without a marketplace is ``mitra:manual``."""
    def field(name):
        return prefix + name
    via = Q(**{field("consignment_partner__isnull"): False}) | Q(**{field("channel"): "abshop"})
    market = Case(When(**{field("channel"): "abshop", field("ab_shop_source"): ""}, then=Value("manual")),
        When(**{field("channel"): "abshop"}, then=F(field("ab_shop_source"))), default=F(field("channel")),
        output_field=CharField())
    return Case(When(via, then=Concat(Value("mitra:"), market)), default=F(field("channel")), output_field=CharField())


def place_box(code):
    """The filter box (``asal``) that lists the sales of one ``place``."""
    return code if code.startswith("mitra:") else f"sendiri:{code}"


def origins(params):
    """The chosen boxes as ``[(seller, channel or "")]``; older links with channel / jenis give the same boxes."""
    chosen = [tuple((value + ":").split(":")[:2]) for value in values(params, "asal")]
    chosen = [(seller, code) for seller, code in chosen if seller in SELLERS and (not code or code in SOLD_ON)]
    if chosen:
        return chosen
    channels, kind = values(params, "channel"), params.get("jenis") or ""
    if "abshop" in channels:
        return [("mitra", "")] + [("sendiri", code) for code in channels if code != "abshop"]
    sellers = {"mitra": ["mitra"], "non": ["sendiri"]}.get(kind, ["sendiri"] if channels else [])
    return [(seller, code) for seller in sellers for code in (channels or [""])]


def origin_table(orders, params, *, with_mitra, extra=()):
    """The own shop / mitra by marketplace boxes: ``{"columns", "rows"}`` with the number of sales in each box.
    ``orders`` is narrowed by every other filter, so a count is what ticking that box shows."""
    counts = {tuple(place_box(code).split(":")): n for code, n in orders.order_by().annotate(place=place())
        .values_list("place").annotate(n=Count("pk"))}
    chosen = set(origins(params))
    asked = {code for _seller, code in [*counts, *chosen]} | set(extra)
    shown = [*ALWAYS_SHOWN, *(code for code in SOLD_ON if code in asked and code not in (*ALWAYS_SHOWN, "abshop"))]
    sellers = [key for key in SELLERS if key == "sendiri" or with_mitra or any(s == "mitra" for s, _c in [*counts, *chosen])]
    return {"columns": [SOLD_ON[code] for code in shown], "rows": [{"label": SELLERS[seller], "cells": [
        {"value": f"{seller}:{code}" if code else seller, "id": f"asal-{seller}-{code or 'semua'}",
            "label": f"{SELLERS[seller]}, {SOLD_ON[code] if code else 'semua'}", "active": (seller, code) in chosen,
            "count": counts.get((seller, code), 0) if code else sum(n for (s, _c), n in counts.items() if s == seller)}
        for code in ["", *shown]]} for seller in sellers]}


def _day(value):
    try:
        return parse_date(value or "")
    except ValueError:
        return None


def _short(day):
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def date_range(params, today):
    """``(start, end, label)``; ``start`` and ``end`` are dates or None."""
    start, end = _day(params.get("date_from")), _day(params.get("date_to"))
    if start and end and start > end:       # typed the wrong way round: the same days, not an empty list
        start, end = end, start
    if start or end:
        label = (f"{_short(start)} – {_short(end)}" if start and end else
            f"Sejak {_short(start)}" if start else f"Sampai {_short(end)}")
        return start, end, label
    month = _day((params.get("month") or "") + "-01") if params.get("month") else None
    if month:
        last = (month.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)
        return month, last, f"{MONTHS[month.month - 1]} {month.year}"
    preset = params.get("range") or ""
    first = today.replace(day=1)
    if preset == "today":
        return today, today, "Hari ini"
    if preset == "7d":
        return today - datetime.timedelta(days=6), today, "7 hari terakhir"
    if preset == "30d":
        return today - datetime.timedelta(days=29), today, "30 hari terakhir"
    if preset == "month":
        return first, today, "Bulan ini"
    if preset == "lastmonth":
        end = first - datetime.timedelta(days=1)
        return end.replace(day=1), end, "Bulan lalu"
    if preset == "year":
        return today.replace(month=1, day=1), today, "Tahun ini"
    if preset == "lastyear":
        return datetime.date(today.year - 1, 1, 1), datetime.date(today.year - 1, 12, 31), f"Tahun {today.year - 1}"
    return None, None, ""


def _amount(value):
    try:
        number = Decimal(str(value or "").replace(".", "").replace(",", "."))
    except InvalidOperation:
        return None
    return number if number >= 0 else None


def _phone_tail(text):
    digits = re.sub(r"\D", "", text)
    if len(digits) < 5:
        return ""
    for prefix in ("62", "0"):
        if digits.startswith(prefix):
            return digits[len(prefix):]
    return digits


def search(qs, text):
    """Invoice number, order ref, buyer, phone, or a product bought on the order."""
    q = Q(customer_name__icontains=text) | Q(invoice_number__icontains=text) \
        | Q(external_order_id__icontains=text) | Q(invoice__number__icontains=text) \
        | Q(invoice__buyer_name__icontains=text)
    tail = _phone_tail(text)
    if tail:
        q |= Q(phone__icontains=tail) | Q(customer__phone__icontains=tail)
    bought = OrderItem.objects.filter(order=OuterRef("pk")).filter(
        Q(name__icontains=text) | Q(sku__icontains=text))
    return qs.filter(q | Q(Exists(bought)))


def apply_filters(qs, params, today=None):
    """Narrow an Order queryset. Returns ``(queryset, active)``; ``active`` lists what is applied
    as ``{"label", "keys"}`` so the page can show removable chips."""
    today = today or datetime.date.today()
    active = []
    text = (params.get("q") or "").strip()
    if text:
        qs = search(qs, text)
        active.append({"label": f"Cari “{text}”", "keys": ["q"]})
    channels, boxes = values(params, "channel"), origins(params) if values(params, "asal") else []
    if boxes:
        wanted = Q()
        for seller, code in boxes:
            box = VIA_MITRA if seller == "mitra" else ~VIA_MITRA
            wanted |= box & _sold_on(code) if code else box
        qs = qs.filter(wanted)
        active.append({"label": " + ".join(f"{SOLD_ON[code]} {SELLERS[seller].lower()}" if code else SELLERS[seller]
            for seller, code in boxes), "keys": ["asal"]})
        channels = []
    if channels:
        sold = Q(channel__in=channels)
        if params.get("jenis") == "mitra":      # "Shopee" with "Ke mitra": a mitra's sale keeps Shopee elsewhere
            sold |= Q(channel="abshop", ab_shop_source__in=channels)
        qs = qs.filter(sold)
        names = dict(Order.CHANNELS)
        active.append({"label": " + ".join(names.get(c, c) for c in channels), "keys": ["channel"]})
    kind = params.get("jenis") or ""
    if kind in MITRA_KINDS and not boxes:   # mitra sales against everything else, on any channel
        qs = qs.filter(consignment_partner__isnull=(kind == "non"))
        active.append({"label": MITRA_KINDS[kind], "keys": ["jenis"]})
    partners = [int(v) for v in values(params, "mitra") if v.isdigit()]
    if partners:   # invoices sold to a mitra (a reseller...) through "Jual ke mitra"
        from apps.settlements.models import ConsignmentPartner
        qs = qs.filter(consignment_partner_id__in=partners)
        names = ConsignmentPartner.objects.filter(pk__in=partners).values_list("name", flat=True)
        active.append({"label": "Mitra: " + " + ".join(names), "keys": ["mitra"]})
    crm = params.get("crm") or ""
    if crm in {"yes", "no"}:
        qs = qs.filter(customer__isnull=(crm == "no"))
        active.append({"label": "Ada di Pelanggan" if crm == "yes" else "Belum di Pelanggan", "keys": ["crm"]})
    status = params.get("status") or ""
    if status:
        qs = qs.filter(status=status)
        label = dict(Order._meta.get_field("status").choices).get(status, status)
        active.append({"label": f"Pesanan: {label}", "keys": ["status"]})
    start, end, label = date_range(params, today)
    if start or end:
        by_invoice, by_order = Q(invoice__isnull=False), Q(invoice__isnull=True)
        if start:
            by_invoice &= Q(invoice__issued_on__gte=start)
            by_order &= Q(created_at__date__gte=start)
        if end:
            by_invoice &= Q(invoice__issued_on__lte=end)
            by_order &= Q(created_at__date__lte=end)
        qs = qs.filter(by_invoice | by_order)
        active.append({"label": label, "keys": ["range", "date_from", "date_to", "month"]})
    low, high = _amount(params.get("min_total")), _amount(params.get("max_total"))
    if low is not None and params.get("min_total"):
        qs = qs.filter(total__gte=low)
    if high is not None and params.get("max_total"):
        qs = qs.filter(total__lte=high)
    if (low is not None and params.get("min_total")) or (high is not None and params.get("max_total")):
        parts = ([f"≥ Rp{angka(low)}"] if low is not None and params.get("min_total") else []) + \
            ([f"≤ Rp{angka(high)}"] if high is not None and params.get("max_total") else [])
        active.append({"label": "Total " + " ".join(parts).replace(",", "."),
            "keys": ["min_total", "max_total"]})
    return qs, active


def apply_sort(qs, code):
    order = {"oldest": ("created_at",), "total_desc": ("-total", "-created_at"),
        "total_asc": ("total", "-created_at"), "due": ("invoice__due_date", "-created_at")}
    # Invoices of one day share their time: the id keeps them in place, so no row repeats or goes missing between pages.
    return qs.order_by(*order.get(code, ("-created_at",)), "-pk")


def apply_tab(qs, code):
    condition = {key: cond for key, _, cond in TABS}.get(code)
    return qs if condition is None else qs.filter(condition)
