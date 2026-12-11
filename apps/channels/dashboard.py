"""Dasbor analisis: one screen to find the variants that sell, with filters that apply to every block.

Every block reads the same lines as Ukuran & varian (`size_analysis`): issued invoice lines of every channel, void,
draft and opening invoices out, units in base units, omzet before PPN and before the invoice discount; returns are
credit-note lines dated in the period. Filters: period, channel, category, product, a product/SKU search, the
buyer (name or customer), warehouse sold from, mitra or not, a colour and a size (dropdowns, or clicking any bar or
matrix cell: cross-filter), and stock status (the variant table only). Reads only."""
import datetime
import math
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from apps.tax.models import CreditNote, CreditNoteItem

from .size_analysis import (
    GRAINS,
    MAX_DAYS,
    MEASURES,
    _category_ids,
    _choice,
    _delta,
    _lines,
    bucket_label,
    bucket_of,
    buckets,
    colour_of,
    period,
    size_of,
    size_order,
)

ZERO = Decimal(0)
TOP_VARIANTS = 25
MATRIX_COLOURS = 10
BREAKDOWN_ROWS = 8
FIELDS = ("invoice__issued_on", "invoice_id", "quantity", "unit_factor", "line_total", "product_id", "variant_id",
    "product__name", "product__sku", "variant__sku", "variant__attributes", "variant__name", "variant__group__name",
    "product__size", "product__color", "invoice__order__channel")


KINDS = [("", "Semua"), ("mitra", "Ke mitra"), ("non", "Bukan mitra")]
STOCK_STATES = [("", "Semua"), ("menipis", "Stok menipis"), ("habis", "Habis"), ("aman", "Stok aman")]
LOW_DAYS = 14


def _int(value):
    try:
        return int(value or 0) or None
    except (TypeError, ValueError):
        return None


def _filters(store, params):
    return {"channel": params.get("channel") or "", "q": (params.get("q") or "").strip(),
        "categories": _category_ids(store, params.get("kategori")) if params.get("kategori") else None,
        "product": _int(params.get("produk")), "buyer": (params.get("pelanggan") or "").strip(),
        "warehouse": _int(params.get("gudang")), "kind": _choice(params.get("jenis"), KINDS, ""),
        "stock": _choice(params.get("stok"), STOCK_STATES, "")}


def _narrow(qs, f, invoice):
    """The filters that `size_analysis._filtered` does not know, on invoice lines or credit-note lines."""
    from django.db.models import Q
    if f["buyer"]:
        qs = qs.filter(Q(**{f"{invoice}buyer_name__icontains": f["buyer"]})
            | Q(**{f"{invoice}order__customer__name__icontains": f["buyer"]}))
    if f["warehouse"]:
        qs = qs.filter(**{f"{invoice}warehouse_id": f["warehouse"]})
    if f["kind"]:
        qs = qs.filter(**{f"{invoice}order__consignment_partner__isnull": f["kind"] == "non"})
    return qs


def _stock_state(row):
    if row["stock"] is None:
        return ""
    if row["stock"] <= 0:
        return "habis"
    return "menipis" if row["low"] else "aman"


def _read(row):
    (day, invoice_id, qty, factor, total, product_id, variant_id, p_name, p_sku, v_sku, attrs, v_name, group,
        p_size, p_colour, channel) = row
    return {"day": day, "invoice": invoice_id, "units": (qty or 0) * (factor or 1), "revenue": total or ZERO,
        "product_id": product_id, "variant_id": variant_id, "product": p_name, "sku": v_sku or p_sku or "",
        "size": size_of(attrs, v_name, p_size), "colour": colour_of(attrs, group, v_name, p_colour),
        "channel": channel or ""}


def _variant_key(line):
    return ("v", line["variant_id"]) if line["variant_id"] else ("p", line["product_id"])


def _keep(line, colour, size):
    return (not colour or line["colour"] == colour) and (not size or line["size"] == size)


def build(store, params, today=None):
    from apps.orders.models import Order
    today = today or datetime.date.today()
    measure = _choice(params.get("ukur"), MEASURES, "unit")
    start, end, label = period(params, today)
    span = (end - start).days + 1
    grain = _choice(params.get("grain"), GRAINS, "day" if span <= 31 else "week" if span <= 180 else "month")
    grain_note = ""
    if grain == "day" and span > MAX_DAYS:
        grain, grain_note = "week", f"Periode lebih dari {MAX_DAYS} hari ditampilkan per minggu."
    filters = _filters(store, params)
    colour, size = (params.get("warna") or "").strip(), (params.get("ukuran") or "").strip()
    names = dict(Order.CHANNELS)
    weight = "units" if measure == "unit" else "revenue"

    every = [_read(r) for r in _narrow(_lines(store, start, end, filters), filters, "invoice__").values_list(*FIELDS)]
    colour_choices = sorted({x["colour"] for x in every}, key=str.lower)
    size_choices = sorted({x["size"] for x in every}, key=size_order)
    lines = [x for x in every if _keep(x, colour, size)]
    before = [_read(r) for r in _narrow(_lines(store, start - datetime.timedelta(days=span),
        start - datetime.timedelta(days=1), filters), filters, "invoice__").values_list(*FIELDS)]
    before = [x for x in before if _keep(x, colour, size)]

    variants = defaultdict(lambda: {"units": ZERO, "revenue": ZERO, "invoices": set(), "previous": ZERO,
        "returned": ZERO})
    info = {}
    cut = {dim: defaultdict(lambda: {"units": ZERO, "revenue": ZERO}) for dim in ("size", "colour", "product", "channel")}
    matrix = defaultdict(lambda: defaultdict(lambda: {"units": ZERO, "revenue": ZERO}))
    series = defaultdict(lambda: {"units": ZERO, "revenue": ZERO})
    invoices = set()
    for x in lines:
        key = _variant_key(x)
        v = variants[key]
        v["units"] += x["units"]
        v["revenue"] += x["revenue"]
        v["invoices"].add(x["invoice"])
        info.setdefault(key, x)
        invoices.add(x["invoice"])
        for dim, value in (("size", x["size"]), ("colour", x["colour"]), ("product", x["product_id"]),
                ("channel", x["channel"])):
            cut[dim][value]["units"] += x["units"]
            cut[dim][value]["revenue"] += x["revenue"]
        matrix[x["colour"]][x["size"]]["units"] += x["units"]
        matrix[x["colour"]][x["size"]]["revenue"] += x["revenue"]
        b = bucket_of(x["day"], grain)
        series[b]["units"] += x["units"]
        series[b]["revenue"] += x["revenue"]
    previous_total = {"units": ZERO, "revenue": ZERO}
    for x in before:
        variants[_variant_key(x)]["previous"] += x[weight]
        info.setdefault(_variant_key(x), x)
        previous_total["units"] += x["units"]
        previous_total["revenue"] += x["revenue"]

    returned_total = ZERO
    returns = CreditNoteItem.objects.filter(note__store=store, note__issued_on__range=(start, end),
        product__isnull=False).exclude(note__status=CreditNote.STATUS_VOID)
    if filters["channel"]:
        returns = returns.filter(note__invoice__order__channel=filters["channel"])
    if filters["categories"] is not None:
        returns = returns.filter(product__category_id__in=filters["categories"])
    if filters["product"]:
        returns = returns.filter(product_id=filters["product"])
    if filters["q"]:
        from django.db.models import Q
        returns = returns.filter(Q(product__name__icontains=filters["q"]) | Q(product__sku__icontains=filters["q"])
            | Q(variant__sku__icontains=filters["q"]))
    returns = _narrow(returns, filters, "note__invoice__")
    for qty, factor, product_id, variant_id, attrs, v_name, group, p_size, p_colour in returns.values_list(
            "quantity", "unit_factor", "product_id", "variant_id", "variant__attributes", "variant__name",
            "variant__group__name", "product__size", "product__color"):
        if not _keep({"colour": colour_of(attrs, group, v_name, p_colour), "size": size_of(attrs, v_name, p_size)},
                colour, size):
            continue
        units = (qty or 0) * (factor or 1)
        key = ("v", variant_id) if variant_id else ("p", product_id)
        if key in variants:
            variants[key]["returned"] += units
        returned_total += units

    total = {"units": sum((v["units"] for v in variants.values()), ZERO),
        "revenue": sum((v["revenue"] for v in variants.values()), ZERO)}
    stock = _stock(store, [k for k, v in variants.items() if v["units"]])
    sold = [(k, v) for k, v in variants.items() if v["units"]]
    sold.sort(key=lambda kv: (-kv[1][weight], -kv[1]["units"]))
    top_value = sold[0][1][weight] if sold else 0
    rows = []
    for rank, (key, v) in enumerate(sold, 1):
        x = info[key]
        on_hand = stock.get(key)
        daily = v["units"] / span
        rows.append({"rank": rank, "key": f"{key[0]}{key[1]}", "product": x["product"], "product_id": x["product_id"],
            "sku": x["sku"], "colour": x["colour"], "size": x["size"], "is_variant": key[0] == "v",
            "units": v["units"], "revenue": v["revenue"], "invoices": len(v["invoices"]), "returned": v["returned"],
            "avg_price": (v["revenue"] / v["units"]).quantize(Decimal(1), rounding=ROUND_HALF_UP),
            "share": _pct(v[weight], total[weight]), "bar": _pct(v[weight], top_value),
            "change": _delta(v[weight], v["previous"]), "stock": on_hand,
            "cover_days": int(on_hand / daily) if on_hand is not None and on_hand > 0 and daily else None,
            "low": bool(on_hand is not None and daily and on_hand / daily < LOW_DAYS)})
    for r in rows:
        r["state"] = _stock_state(r)
    listed = [r for r in rows if r["state"] == filters["stock"]] if filters["stock"] else rows
    shown = listed[:TOP_VARIANTS]
    cumulative, top80 = ZERO, 0
    for r in rows:
        if total[weight] and cumulative / total[weight] >= Decimal("0.8"):
            break
        cumulative += r["units"] if measure == "unit" else r["revenue"]
        top80 += 1

    product_names = {x["product_id"]: x["product"] for x in lines}
    breakdowns = {
        "size": _breakdown(cut["size"], weight, lambda k: k, size_sort=True),
        "colour": _breakdown(cut["colour"], weight, lambda k: k),
        "product": _breakdown(cut["product"], weight, lambda k: product_names.get(k, "-")),
        "channel": _breakdown(cut["channel"], weight, lambda k: names.get(k, k or "Lainnya")),
    }

    sizes = sorted({s for c in matrix.values() for s in c}, key=size_order)
    colours = sorted(matrix, key=lambda c: -sum(cell[weight] for cell in matrix[c].values()))[:MATRIX_COLOURS]
    peak = max((matrix[c][s][weight] for c in colours for s in sizes), default=0) or 1
    grid = [{"colour": c, "total": sum((matrix[c][s][weight] for s in sizes), ZERO),
        "cells": [{"size": s, "value": matrix[c][s][weight], "short": _short(matrix[c][s][weight], measure),
            "units": matrix[c][s]["units"],
            "revenue": matrix[c][s]["revenue"],
            "level": 0 if not matrix[c][s][weight] else max(1, min(5, math.ceil(float(matrix[c][s][weight] / peak) * 5)))}
            for s in sizes]} for c in colours]
    best_cell = max(((c["colour"], cell) for c in grid for cell in c["cells"]), key=lambda t: t[1]["value"],
        default=None)

    columns = buckets(start, end, grain)
    series_peak = max((series[b][weight] for b in columns), default=0) or 1
    step = max(1, math.ceil(len(columns) / 12))
    trend = [{"tick": n % step == 0, "label": bucket_label(b, grain), "value": series[b][weight],
        "units": series[b]["units"], "revenue": series[b]["revenue"],
        "height": _pct(series[b][weight], series_peak)} for n, b in enumerate(columns)]
    best_bucket = max(trend, key=lambda r: r["value"], default=None)
    return {"start": start, "end": end, "label": label, "span": span, "measure": measure, "grain": grain,
        "grain_label": dict(GRAINS)[grain], "grain_note": grain_note,
        "colour": colour, "size": size, "product_id": filters["product"],
        "product_name": product_names.get(filters["product"]) if filters["product"] else "",
        "units": total["units"], "revenue": total["revenue"], "invoices": len(invoices),
        "variants": len(rows), "returned": returned_total,
        "return_pct": _pct(returned_total, total["units"]),
        "avg_price": (total["revenue"] / total["units"]).quantize(Decimal(1), rounding=ROUND_HALF_UP)
            if total["units"] else ZERO,
        "change": _delta(total[weight], previous_total[weight]), "previous": previous_total[weight],
        "top": rows[0] if rows else None, "top80": top80, "rows": shown, "more": max(0, len(listed) - len(shown)),
        "all_rows": listed, "listed": len(listed), "stock_state": filters["stock"],
        "colour_choices": colour_choices, "size_choices": size_choices,
        "active": _active(params, filters, colour, size), "breakdowns": breakdowns, "sizes": sizes, "grid": grid,
        "grid_more": max(0, len(matrix) - len(colours)),
        "best_cell": {"colour": best_cell[0], **best_cell[1]} if best_cell and best_cell[1]["value"] else None,
        "trend": trend, "trend_peak": max((t["value"] for t in trend), default=0),
        "best_bucket": best_bucket if best_bucket and best_bucket["value"] else None,
        "slow": [r for r in rows if r["low"]][:5]}


def _active(params, f, colour, size):
    """How many filters narrow the dashboard beyond period, measure and grain (the filter card's "n saringan")."""
    return sum(bool(v) for v in (f["channel"], f["q"], params.get("kategori"), f["product"], f["buyer"],
        f["warehouse"], f["kind"], f["stock"], colour, size))


def _short(value, measure):
    """A matrix cell's figure: units as a whole number, omzet in millions ("11,2 jt") so the cell stays narrow."""
    if not value:
        return ""
    if measure == "unit":
        return f"{value:,.0f}".replace(",", ".")
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}".replace(".", ",") + " jt"
    return f"{value / 1_000:.0f} rb"


def _pct(part, whole):
    return float(Decimal(part) * 100 / Decimal(whole)) if whole else 0.0


def _breakdown(table, weight, name, size_sort=False):
    rows = [{"key": k, "label": name(k), "units": v["units"], "revenue": v["revenue"], "value": v[weight]}
        for k, v in table.items() if v["units"]]
    rows.sort(key=lambda r: -r["value"])
    whole = sum((r["value"] for r in rows), ZERO)
    peak = rows[0]["value"] if rows else 0
    for r in rows:
        r["share"], r["bar"] = _pct(r["value"], whole), _pct(r["value"], peak)
    shown = rows[:BREAKDOWN_ROWS]
    if size_sort:
        shown.sort(key=lambda r: size_order(r["key"]))
    return {"rows": shown, "more": max(0, len(rows) - BREAKDOWN_ROWS), "count": len(rows)}


def _stock(store, keys):
    """Units held now per variant (``ProductVariant.stock``) or per product without variants (its levels)."""
    from django.db.models import Sum

    from apps.catalog.models import InventoryLevel, ProductVariant
    variant_ids = [k[1] for k in keys if k[0] == "v"]
    product_ids = [k[1] for k in keys if k[0] == "p"]
    out = {("v", pk): units for pk, units in ProductVariant.objects.filter(product__store=store,
        pk__in=variant_ids).values_list("pk", "stock")}
    for pk, units in InventoryLevel.objects.filter(product__store=store, product_id__in=product_ids).values(
            "product_id").annotate(n=Sum("on_hand")).values_list("product_id", "n"):
        out[("p", pk)] = units or 0
    return out
