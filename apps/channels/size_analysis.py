"""Analisis ukuran & varian: which size (40, 41, 42…), colour, product or channel sells most, and how it moves
day by day, week by week or month by month.

Read from issued invoice lines (every channel: own sales, Banyak invoice, sheet imports, marketplace files, POS),
so the figures are the books' sales. Void invoices and opening invoices (saldo awal) are left out. Units are base
units (a line sold per dus counts its pcs); omzet is the line value before PPN and before the invoice-level
discount. Returns are credit-note lines dated in the period, counted against the same key. Reads only."""
import datetime
import math
import re
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from apps.tax.models import CreditNote, CreditNoteItem, Invoice, InvoiceItem

from .invoice_filters import date_range

DIMENSIONS = [("ukuran", "Ukuran"), ("warna", "Warna / varian"), ("produk", "Produk"), ("channel", "Channel")]
GRAINS = [("day", "Harian"), ("week", "Mingguan"), ("month", "Bulanan")]
MEASURES = [("unit", "Unit terjual"), ("omzet", "Omzet")]
PRESETS = [("7d", "7 hari"), ("30d", "30 hari"), ("90d", "90 hari"), ("month", "Bulan ini"),
    ("lastmonth", "Bulan lalu"), ("12m", "12 bulan"), ("year", "Tahun ini"),
    ("lastyear", "Tahun lalu")]
SORTS = [("laris", "Terlaris"), ("ukuran", "Urutan ukuran")]
NO_SIZE, NO_COLOUR = "Tanpa ukuran", "Tanpa varian"
MAX_DAYS = 92        # beyond this a daily trend becomes weekly (columns would be unreadable)
PIVOT_ROWS = 15      # the heatmap shows the top keys; the ranking lists them all
LETTER_SIZES = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL", "3XL", "4XL", "5XL", "ALL SIZE"]
MONTHS = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")


def size_of(attributes, name, product_size):
    """The size a line was sold in: the variant's Ukuran, else the last part of an older "Hitam / 41" name,
    else the product's own Ukuran field. Letter sizes are upper case (s = S); amounts keep their spelling
    ("250 g", "1 kg")."""
    size = str((attributes or {}).get("Ukuran") or "").strip()
    if not size and not attributes and name and " / " in name:      # only an older row without its columns
        size = name.rsplit(" / ", 1)[1].strip()
    size = " ".join((size or (product_size or "").strip()).split())
    if size.upper() in LETTER_SIZES or len(size) <= 3:       # s / xl / 2t typed in any case are one size
        size = size.upper()
    return size or NO_SIZE


def colour_of(attributes, group_name, name, product_colour):
    attributes = attributes or {}
    colour = str(attributes.get("Varian") or attributes.get("Warna") or group_name or "").strip()
    if not colour and not attributes and name and " / " in name:    # "Bubuk / 250 g" with columns is no colour
        colour = name.split(" / ", 1)[0].strip()
    return colour or (product_colour or "").strip() or NO_COLOUR


UNITS = {"MG": 0.001, "G": 1, "GR": 1, "GRAM": 1, "KG": 1000, "ML": 1, "CL": 10, "L": 1000, "LT": 1000, "LITER": 1000,
    "LITRE": 1000, "CC": 1, "PCS": 1, "BIJI": 1}


def size_order(key):
    """Natural order of sizes: numbers by value (28 … 45), amounts by their weight or volume (250 g < 500 g < 1 kg,
    100 ml < 1 L), letter sizes S < M < L < XL, the rest by name."""
    text = str(key).upper()
    number = re.fullmatch(r"(\d+(?:[.,]\d+)?)", text)
    if number:
        return (0, float(number.group(1).replace(",", ".")), text)
    amount = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*([A-Z]+)", text)
    if amount and amount.group(2) in UNITS:
        return (0, float(amount.group(1).replace(",", ".")) * UNITS[amount.group(2)], text)
    if text in LETTER_SIZES:
        return (1, LETTER_SIZES.index(text), text)
    return (3 if text == NO_SIZE.upper() else 2, 0, text)


def period(params, today):
    """``(start, end, label)`` for the presets of this page (30 hari by default)."""
    preset = params.get("range") or ""
    if not any(params.get(k) for k in ("range", "date_from", "date_to")):
        preset = "30d"
    if preset == "90d" and not params.get("date_from"):
        return today - datetime.timedelta(days=89), today, "90 hari terakhir"
    if preset == "12m" and not params.get("date_from"):
        months = today.year * 12 + today.month - 1 - 11          # this month and the 11 before it
        start = datetime.date(months // 12, months % 12 + 1, 1)
        return start, today, "12 bulan terakhir"
    start, end, label = date_range({**{k: params.get(k) for k in ("date_from", "date_to")}, "range": preset}, today)
    end = min(end or today, today)
    start = start or end - datetime.timedelta(days=29)
    if start > end:
        start, end = end, start
    return start, end, label or f"{start:%d/%m/%Y} – {end:%d/%m/%Y}"


def bucket_of(day, grain):
    if grain == "week":
        return day - datetime.timedelta(days=day.weekday())
    if grain == "month":
        return day.replace(day=1)
    return day


def buckets(start, end, grain):
    out, day = [], bucket_of(start, grain)
    while day <= end:
        out.append(day)
        if grain == "month":
            day = (day.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
        else:
            day += datetime.timedelta(days=7 if grain == "week" else 1)
    return out


def bucket_label(day, grain):
    if grain == "month":
        return f"{MONTHS[day.month - 1]} {day:%y}"
    if grain == "week":
        return f"{day.day} {MONTHS[day.month - 1]}"
    return f"{day.day}/{day.month}"


def _choice(value, choices, default):
    return value if value in dict(choices) else default


def _category_ids(store, category_id):
    from apps.catalog.models import Category
    try:
        root = Category.objects.get(store=store, pk=int(category_id))
    except (Category.DoesNotExist, TypeError, ValueError):
        return None
    ids, frontier = {root.pk}, [root.pk]
    while frontier:
        frontier = list(Category.objects.filter(store=store, parent_id__in=frontier).values_list("pk", flat=True))
        ids.update(frontier)
    return ids


def _lines(store, start, end, filters):
    lines = InvoiceItem.objects.filter(invoice__store=store, invoice__issued_on__range=(start, end),
        product__isnull=False).exclude(invoice__status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exclude(
        invoice__order__order_type="opening")
    return _filtered(lines, filters)


def _filtered(qs, filters):
    if filters.get("channel"):
        qs = qs.filter(invoice__order__channel=filters["channel"]) if hasattr(qs.model, "invoice") else qs
    if filters.get("categories") is not None:
        qs = qs.filter(product__category_id__in=filters["categories"])
    if filters.get("product"):
        qs = qs.filter(product_id=filters["product"])
    if filters.get("q"):
        from django.db.models import Q
        q = filters["q"]
        qs = qs.filter(Q(product__name__icontains=q) | Q(product__sku__icontains=q) | Q(variant__sku__icontains=q))
    return qs


LINE_FIELDS = ("variant__attributes", "variant__name", "variant__group__name", "product_id", "product__name",
    "product__size", "product__color", "invoice__order__channel")


def _key(dim, row, channel_names):
    attributes, name, group, _product_id, product_name, p_size, p_colour, channel = row
    if dim == "ukuran":
        return size_of(attributes, name, p_size)
    if dim == "warna":
        return colour_of(attributes, group, name, p_colour)
    if dim == "produk":
        return product_name
    return channel_names.get(channel, channel or "Lainnya")


def _matches(selected, key):
    return not selected or key == selected


def analyze(store, params, today=None):
    from apps.orders.models import Order
    today = today or datetime.date.today()
    dim = _choice(params.get("dim"), DIMENSIONS, "ukuran")
    measure = _choice(params.get("ukur"), MEASURES, "unit")
    sort = _choice(params.get("urut"), SORTS, "laris")
    start, end, label = period(params, today)
    span = (end - start).days + 1
    default_grain = "day" if span <= 31 else "week" if span <= 180 else "month"
    grain = _choice(params.get("grain"), GRAINS, default_grain)
    grain_note = ""
    if grain == "day" and span > MAX_DAYS:
        grain, grain_note = "week", f"Periode lebih dari {MAX_DAYS} hari ditampilkan per minggu."
    filters = {"channel": params.get("channel") or "", "q": (params.get("q") or "").strip(),
        "categories": _category_ids(store, params.get("kategori")) if params.get("kategori") else None}
    try:
        filters["product"] = int(params.get("produk") or 0) or None
    except ValueError:
        filters["product"] = None
    selected = (params.get("pilih") or "").strip()
    channel_names = dict(Order.CHANNELS)

    per_key = defaultdict(lambda: {"units": Decimal(0), "revenue": Decimal(0), "invoices": set(), "returned": Decimal(0),
        "returned_value": Decimal(0), "previous": Decimal(0), "previous_revenue": Decimal(0), "products": set()})
    cells = defaultdict(lambda: defaultdict(lambda: [Decimal(0), Decimal(0)]))   # key → bucket → [units, revenue]
    series = defaultdict(lambda: [Decimal(0), Decimal(0)])                        # bucket → totals (selected key)
    rows = _lines(store, start, end, filters).values_list("invoice__issued_on", "invoice_id", "quantity",
        "unit_factor", "line_total", *LINE_FIELDS)
    for day, invoice_id, qty, factor, total, *rest in rows:
        key = _key(dim, rest, channel_names)
        units = (qty or 0) * (factor or 1)
        entry = per_key[key]
        entry["units"] += units
        entry["revenue"] += total or 0
        entry["invoices"].add(invoice_id)
        entry["products"].add(rest[3])
        b = bucket_of(day, grain)
        cells[key][b][0] += units
        cells[key][b][1] += total or 0
        if _matches(selected, key):
            series[b][0] += units
            series[b][1] += total or 0

    # The same span just before, for "vs periode sebelumnya".
    before_start, before_end = start - datetime.timedelta(days=span), start - datetime.timedelta(days=1)
    for qty, factor, total, *rest in _lines(store, before_start, before_end, filters).values_list(
            "quantity", "unit_factor", "line_total", *LINE_FIELDS):
        key = _key(dim, rest, channel_names)
        per_key[key]["previous"] += (qty or 0) * (factor or 1)
        per_key[key]["previous_revenue"] += total or 0

    returns = CreditNoteItem.objects.filter(note__store=store, note__issued_on__range=(start, end),
        product__isnull=False).exclude(note__status=CreditNote.STATUS_VOID)
    if filters["channel"]:
        returns = returns.filter(note__invoice__order__channel=filters["channel"])
    returns = _filtered(returns, {**filters, "channel": ""})
    for qty, factor, total, *rest in returns.values_list("quantity", "unit_factor", "line_total",
            "variant__attributes", "variant__name", "variant__group__name", "product_id", "product__name",
            "product__size", "product__color", "note__invoice__order__channel"):
        key = _key(dim, rest, channel_names)
        per_key[key]["returned"] += (qty or 0) * (factor or 1)
        per_key[key]["returned_value"] += total or 0

    stock = _stock(store, dim, filters) if dim != "channel" else {}
    sold = [(k, v) for k, v in per_key.items() if v["units"] or v["returned"]]
    total_units = sum(v["units"] for _, v in sold) or Decimal(0)
    total_revenue = sum(v["revenue"] for _, v in sold) or Decimal(0)
    weight = "units" if measure == "unit" else "revenue"
    top_value = max((v[weight] for _, v in sold), default=0) or 1
    table = []
    for key, v in sold:
        net = v["units"] - v["returned"]
        daily = v["units"] / span if span else 0
        on_hand = stock.get(key)
        table.append({"key": key, "units": v["units"], "revenue": v["revenue"], "invoices": len(v["invoices"]),
            "returned": v["returned"], "net": net,
            "return_pct": float(v["returned"] / v["units"] * 100) if v["units"] else 0.0,
            "avg_price": (v["revenue"] / v["units"]).quantize(Decimal(1), rounding=ROUND_HALF_UP) if v["units"] else Decimal(0),
            "share": float(v[weight] / (total_units if measure == "unit" else total_revenue) * 100)
                if (total_units if measure == "unit" else total_revenue) else 0.0,
            "bar": float(v[weight] / top_value * 100) if top_value else 0.0,
            "previous": v["previous"] if measure == "unit" else v["previous_revenue"],
            "change": _delta(v[weight], v["previous"] if measure == "unit" else v["previous_revenue"]),
            "stock": on_hand,
            "cover_days": int(on_hand / daily) if on_hand is not None and daily and on_hand > 0 else None,
            "value": v[weight]})
    if sort == "ukuran" and dim == "ukuran":
        table.sort(key=lambda r: size_order(r["key"]))
    else:
        table.sort(key=lambda r: (-r["value"], str(r["key"])))
    ranked = sorted(table, key=lambda r: -r["value"])
    top = ranked[0] if ranked else None

    columns = buckets(start, end, grain)
    index = 0 if measure == "unit" else 1
    series_rows, peak = [], max((series[b][index] for b in columns), default=0) or 1
    step = max(1, math.ceil(len(columns) / 12))   # at most ~12 date labels under the columns
    for n, b in enumerate(columns):
        value = series[b][index]
        series_rows.append({"tick": n % step == 0, "start": b, "label": bucket_label(b, grain), "value": value,
            "units": series[b][0], "revenue": series[b][1], "height": float(value / peak * 100) if peak else 0.0})
    pivot_keys = [r["key"] for r in (table if sort == "ukuran" and dim == "ukuran" else ranked)][:PIVOT_ROWS]
    if sort == "ukuran" and dim == "ukuran":
        pivot_keys = [r["key"] for r in sorted(ranked[:PIVOT_ROWS], key=lambda r: size_order(r["key"]))]
    cell_peak = max((cells[k][b][index] for k in pivot_keys for b in columns), default=0) or 1
    pivot = []
    for key in pivot_keys:
        row_cells = []
        for b in columns:
            value = cells[key][b][index]
            row_cells.append({"value": value, "label": bucket_label(b, grain),
                "level": 0 if not value else max(1, min(5, math.ceil(float(value / cell_peak) * 5)))})
        pivot.append({"key": key, "cells": row_cells, "total": sum(c["value"] for c in row_cells),
            "selected": key == selected})
    best_bucket = max(series_rows, key=lambda r: r["value"], default=None)
    return {"product_id": filters["product"], "dim": dim, "dim_label": dict(DIMENSIONS)[dim], "measure": measure, "grain": grain,
        "grain_label": dict(GRAINS)[grain], "grain_note": grain_note, "sort": sort, "start": start, "end": end,
        "label": label, "span": span, "selected": selected if selected in per_key else "",
        "units": total_units, "revenue": total_revenue,
        "returned": sum(v["returned"] for _, v in sold), "keys": len(table), "top": top,
        "rows": table, "series": series_rows,
        "series_peak": max((r["value"] for r in series_rows), default=0), "pivot": pivot,
        "pivot_more": max(0, len(table) - PIVOT_ROWS), "columns": [bucket_label(b, grain) for b in columns],
        "best_bucket": best_bucket if best_bucket and best_bucket["value"] else None,
        "previous_units": sum(v["previous"] for v in per_key.values()),
        "previous_revenue": sum(v["previous_revenue"] for v in per_key.values()),
        "change": _delta(total_units if measure == "unit" else total_revenue,
            sum(v["previous" if measure == "unit" else "previous_revenue"] for v in per_key.values()))}


def _delta(now, before):
    if not before:
        return None
    return float((Decimal(now) - Decimal(before)) / Decimal(before) * 100)


def _stock(store, dim, filters):
    """Units on the shelf now per key (sizes and colours from active variants; a product's own stock when it
    has no variants), so the ranking can say how many days the stock lasts at this pace."""
    from apps.catalog.models import InventoryLevel, ProductVariant
    out = defaultdict(int)
    variants = _filtered(ProductVariant.objects.filter(product__store=store, is_active=True),
        {**filters, "channel": "", "q": ""})
    if filters.get("q"):
        from django.db.models import Q
        variants = variants.filter(Q(product__name__icontains=filters["q"]) | Q(product__sku__icontains=filters["q"])
            | Q(sku__icontains=filters["q"]))
    with_variants = set()
    for attributes, name, group, product_id, product_name, p_size, p_colour, units in variants.values_list(
            "attributes", "name", "group__name", "product_id", "product__name", "product__size", "product__color",
            "stock"):
        with_variants.add(product_id)
        out[_key(dim, (attributes, name, group, product_id, product_name, p_size, p_colour, ""), {})] += units
    levels = InventoryLevel.objects.filter(product__store=store).exclude(product_id__in=with_variants)
    levels = _filtered(levels, {**filters, "channel": "", "q": ""})
    if filters.get("q"):
        from django.db.models import Q
        levels = levels.filter(Q(product__name__icontains=filters["q"]) | Q(product__sku__icontains=filters["q"]))
    for product_id, product_name, p_size, p_colour, units in levels.values_list("product_id", "product__name",
            "product__size", "product__color", "on_hand"):
        out[_key(dim, (None, "", None, product_id, product_name, p_size, p_colour, ""), {})] += units
    return dict(out)
