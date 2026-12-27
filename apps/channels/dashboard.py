"""Dasbor analisis: one screen to find the variants that sell, with filters that apply to every block.

Every block reads the same lines as Ukuran & varian (`size_analysis`): issued invoice lines of every channel, void,
draft and opening invoices out, units in base units, omzet before PPN and before the invoice discount; returns are
credit-note lines dated in the period. Filters: period, channel, category, product, a product/SKU search, the
buyer (name or customer), warehouse sold from, mitra or not, a colour and a size (dropdowns, or clicking any bar or
matrix cell: cross-filter), the buyer's province, and stock status (the variant table only).

Laba kotor = omzet − HPP, the cost booked with the sale (`OrderItem.unit_cost` of the invoice's order, per product
and size, as Penjualan rinci reads it), before the marketplace cut, courier and returns; lines whose sale booked no
cost count no HPP and are reported (`no_cost`). Reads only."""
import datetime
import math
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from apps.shops import places
from apps.tax.models import CreditNote, CreditNoteItem

from .size_analysis import (
    GRAINS,
    MAX_DAYS,
    NO_COLOUR,
    NO_SIZE,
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
BREAKDOWN_ROWS = 6
FIELDS = ("invoice__issued_on", "invoice_id", "quantity", "unit_factor", "line_total", "product_id", "variant_id",
    "product__name", "product__sku", "variant__sku", "variant__attributes", "variant__name", "variant__group__name",
    "product__size", "product__color", "invoice__order__channel", "invoice__order_id",
    "invoice__order__province", "invoice__order__channel_order__buyer__province", "invoice__buyer_name",
    "invoice__order__customer_id", "invoice__order__customer__name", "product__category_id", "product__category__name",
    "invoice__order__city", "invoice__order__channel_order__buyer__city", "invoice__buyer_address")
MEASURES = [("unit", "Unit terjual"), ("omzet", "Omzet"), ("laba", "Laba kotor")]
WEIGHTS = {"unit": "units", "omzet": "revenue", "laba": "profit"}
WORDS = {"unit": "unit", "omzet": "omzet", "laba": "laba kotor"}
NO_PROVINCE = "Tanpa provinsi"
NO_CITY = "Tanpa kota"
NO_CATEGORY = "Tanpa kategori"
CORE_ATTRIBUTES = {"Varian", "Warna", "Ukuran"}      # the product page's own Warna / Ukuran columns
EXTRA_CARDS = 3                                      # cards for a company's own columns (Bahan, Rasa, Berat…)
AXES = [("warna", "Warna"), ("ukuran", "Ukuran")]
PLACE_AXES = [("provinsi", "Provinsi"), ("kota", "Kota")]
NO_BUYER = "Tanpa nama pembeli"
TOP_LIST = 6
SUMS = ("units", "revenue", "cost", "profit")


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
        "stock": _choice(params.get("stok"), STOCK_STATES, ""), "province": (params.get("provinsi") or "").strip(),
        "city": (params.get("kota") or "").strip(),
        "variant": _int(params.get("varian"))}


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
        p_size, p_colour, channel, order_id, province, buyer_province, buyer_name, customer_id, customer_name,
        category_id, category_name, city, buyer_city, address) = row
    province, city = _where(province or buyer_province, city or buyer_city, address)
    buyer = (customer_name or buyer_name or "").strip()
    return {"day": day, "invoice": invoice_id, "units": (qty or 0) * (factor or 1), "revenue": total or ZERO,
        "product_id": product_id, "variant_id": variant_id, "product": p_name, "sku": v_sku or p_sku or "",
        "size": size_of(attrs, v_name, p_size), "colour": colour_of(attrs, group, v_name, p_colour),
        "channel": channel or "", "order": order_id,
        "province": province, "city": city,
        "buyer": f"c{customer_id}" if customer_id else (buyer.lower() or "-"), "buyer_name": buyer or NO_BUYER,
        "category": category_id or 0, "category_name": category_name or NO_CATEGORY,
        "extra": _extras(attrs)}


def _extras(attrs):
    """A variant's own columns beyond Warna and Ukuran (Bahan, Motif, Rasa, Berat…), as typed on the product page."""
    if not isinstance(attrs, dict):
        return {}
    return {str(k).strip(): str(v).strip() for k, v in attrs.items()
        if k not in CORE_ATTRIBUTES and str(k).strip() and str(v or "").strip()}


def _attribute(params):
    """The "Atribut lain" filter, ``Bahan=Katun`` → ("Bahan", "Katun")."""
    key, _sep, value = (params.get("atribut") or "").partition("=")
    return (key.strip(), value.strip()) if key.strip() and value.strip() else None


def _attr_ok(line, attribute):
    return not attribute or line["extra"].get(attribute[0]) == attribute[1]


def variant_name(line):
    """A variant named by the parts it has: "Hitam / 42", "Bubuk / 250 g", "Katun / M", "Coklat"; never "Tanpa
    varian / …" for a shop that does not use colours."""
    parts = [line["colour"]] if line["colour"] != NO_COLOUR else []
    parts += [v for v in line["extra"].values()]
    parts += [line["size"]] if line["size"] != NO_SIZE else []
    return " / ".join(parts) or line["product"]


def _axis_value(line, axis):
    if axis == "warna":
        return line["colour"] if line["colour"] != NO_COLOUR else ""
    if axis == "ukuran":
        return line["size"] if line["size"] != NO_SIZE else ""
    if axis == "provinsi":
        return line["province"] if line["province"] != NO_PROVINCE else ""
    if axis == "kota":
        return line["city"] if line["city"] != NO_CITY else ""
    return line["extra"].get(axis[2:], "")


def _axis_detail(axis, value):
    """The side panel's field and value for one side of the grid (warna Hitam, ukuran 41, atribut Bahan=Katun)."""
    if axis in ("warna", "ukuran", "provinsi", "kota"):
        return axis, value
    return "atribut", f"{axis[2:]}={value}"


def _ever_sold(store):
    """Whether the company has issued any sale at all: a new client gets a start guide, not "change the filter"."""
    from apps.tax.models import Invoice, InvoiceItem
    return InvoiceItem.objects.filter(invoice__store=store, product__isnull=False).exclude(
        invoice__status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exists()


def _where(province, city, address):
    """Where a buyer lives: the order's or the marketplace buyer's province and city, else what the address says."""
    if not province:
        found, town = places.from_address(address)
        province, city = found, city or town
    return places.province(province) or NO_PROVINCE, places.city(city) or NO_CITY


def _with_cost(lines):
    """Each line's HPP from its order's lines of the same product and size (cost per base unit x units)."""
    from apps.orders.models import OrderItem
    per_unit = defaultdict(lambda: [ZERO, ZERO])          # (order, product, variant) -> [cost, units with cost]
    orders = sorted({x["order"] for x in lines}, key=str)
    for at in range(0, len(orders), 2000):                    # a year of a busy shop: keep each IN list small
        for order_id, product_id, variant_id, qty, cost in OrderItem.objects.filter(
                order_id__in=orders[at:at + 2000]).values_list("order_id", "product_id", "variant_id",
                "quantity", "unit_cost"):
            if cost is not None and qty:
                slot = per_unit[(order_id, product_id, variant_id)]
                slot[0] += cost * qty
                slot[1] += qty
    for x in lines:
        cost, units = per_unit.get((x["order"], x["product_id"], x["variant_id"]), (ZERO, ZERO))
        x["no_cost"] = ZERO if units else x["units"]
        x["cost"] = (cost / units * x["units"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if units else ZERO
        x["profit"] = x["revenue"] - x["cost"]
    return lines


def _sums():
    return dict.fromkeys(SUMS, ZERO)


def _add(target, x):
    for k in SUMS:
        target[k] += x[k]


def _variant_key(line):
    return ("v", line["variant_id"]) if line["variant_id"] else ("p", line["product_id"])


def _keep(line, colour, size, province="", city=""):
    return ((not colour or line["colour"] == colour) and (not size or line["size"] == size)
        and (not province or line.get("province") == province) and (not city or line.get("city") == city))


def _choices(lines, weight, colour, size, province, city):
    """Sizes, provinces and cities to click on (Beranda's board): each list keeps every other filter but not its own,
    so the one picked stands beside the rest and another is one click away."""
    out = {}
    for dim, kept in (("size", (colour, "", province, city)), ("province", (colour, size)),
            ("city", (colour, size, province))):
        table = defaultdict(_sums)
        for x in lines:
            if _keep(x, *kept):
                _add(table[x[dim]], x)
        blank = {"size": NO_SIZE, "province": NO_PROVINCE, "city": NO_CITY}[dim]
        missing = table.pop(blank, None)
        out[dim] = {**_breakdown(table, weight, lambda k: k), "missing": missing["units"] if missing else ZERO}
    out["size"]["all"].sort(key=lambda r: size_order(r["key"]))
    return out


def _product_choices(store, start, end, filters):
    """Products sold in the period under every other filter (never the whole catalogue: a SaaS client may have
    thousands), by name."""
    others = {**filters, "product": None}
    return sorted(set(_narrow(_lines(store, start, end, others), others, "invoice__").values_list(
        "product_id", "product__name")), key=lambda t: (t[1] or "").lower())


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
    weight = WEIGHTS[measure]
    province, city = filters["province"], filters["city"]

    attribute = _attribute(params)
    every = [_read(r) for r in _narrow(_lines(store, start, end, filters), filters, "invoice__").values_list(*FIELDS)]
    if filters["variant"]:
        every = [x for x in every if x["variant_id"] == filters["variant"]]
    colour_choices = sorted({x["colour"] for x in every if _keep(x, "", "", province, city) and _attr_ok(x, attribute)
        and x["colour"] != NO_COLOUR}, key=str.lower)
    size_choices = sorted({x["size"] for x in every if _keep(x, "", "", province, city) and _attr_ok(x, attribute)
        and x["size"] != NO_SIZE}, key=size_order)
    province_choices = sorted({x["province"] for x in every if _keep(x, colour, size) and _attr_ok(x, attribute)},
        key=lambda p: (p == NO_PROVINCE, p.lower()))
    attribute_choices = sorted({(k, v) for x in every if _keep(x, colour, size, province, city) for k, v in x["extra"].items()},
        key=lambda kv: (kv[0].lower(), size_order(kv[1])))
    every = _with_cost([x for x in every if _attr_ok(x, attribute)])
    lines = [x for x in every if _keep(x, colour, size, province, city)]
    before = [_read(r) for r in _narrow(_lines(store, start - datetime.timedelta(days=span),
        start - datetime.timedelta(days=1), filters), filters, "invoice__").values_list(*FIELDS)]
    before = _with_cost([x for x in before if _keep(x, colour, size, province, city) and _attr_ok(x, attribute)
        and (not filters["variant"] or x["variant_id"] == filters["variant"])])

    variants = defaultdict(lambda: {**_sums(), "invoices": set(), "previous": ZERO, "returned": ZERO,
        "no_cost": ZERO})
    info = {}
    cut = {dim: defaultdict(_sums) for dim in ("size", "colour", "product", "channel", "province", "city", "category",
        "buyer")}
    buyer_invoices = defaultdict(set)
    buyer_names, category_names, buyer_last = {}, {}, {}
    extra_cut = defaultdict(lambda: defaultdict(_sums))
    axes = AXES + [(f"a:{k}", k) for k in sorted({k for x in lines for k in x["extra"]}, key=str.lower)]
    axes += PLACE_AXES                                                                    # last: never the first choice
    axes = [(code, name) for code, name in axes if any(_axis_value(x, code) for x in lines)]   # only what was used
    axis_names = dict(axes)
    codes = [code for code, _name in axes]
    default_rows = "warna" if "warna" in codes else next((c for c in codes if c != "ukuran"), "")
    default_cols = "ukuran" if "ukuran" in codes and default_rows != "ukuran" else next(
        (c for c in codes if c != default_rows), "")
    rows_axis = params.get("baris") if params.get("baris") in axis_names else default_rows
    cols_axis = params.get("kolom") if params.get("kolom") in axis_names else default_cols
    if rows_axis == cols_axis:
        rows_axis, cols_axis = default_rows, default_cols
    axis_names.setdefault("", "")
    matrix = defaultdict(lambda: defaultdict(_sums))
    series = defaultdict(_sums)
    invoices = set()
    no_cost = ZERO
    for x in lines:
        key = _variant_key(x)
        v = variants[key]
        _add(v, x)
        v["no_cost"] += x["no_cost"]
        no_cost += x["no_cost"]
        v["invoices"].add(x["invoice"])
        info.setdefault(key, x)
        invoices.add(x["invoice"])
        for dim, value in (("size", x["size"]), ("colour", x["colour"]), ("product", x["product_id"]),
                ("channel", x["channel"]), ("province", x["province"]), ("city", x["city"]), ("category", x["category"]),
                ("buyer", x["buyer"])):
            _add(cut[dim][value], x)
        buyer_invoices[x["buyer"]].add(x["invoice"])
        buyer_last[x["buyer"]] = max(buyer_last.get(x["buyer"], x["day"]), x["day"])
        buyer_names.setdefault(x["buyer"], x["buyer_name"])
        category_names.setdefault(x["category"], x["category_name"])
        for k, value in x["extra"].items():
            _add(extra_cut[k][f"{k}={value}"], x)
        row_value = _axis_value(x, rows_axis) if rows_axis else ""
        col_value = _axis_value(x, cols_axis) if cols_axis else ""
        if row_value and col_value:
            _add(matrix[row_value][col_value], x)
        _add(series[bucket_of(x["day"], grain)], x)
    previous_total = _sums()
    previous_invoices = {x["invoice"] for x in before}
    for x in before:
        variants[_variant_key(x)]["previous"] += x[weight]
        info.setdefault(_variant_key(x), x)
        _add(previous_total, x)

    returned_total = ZERO
    returns = CreditNoteItem.objects.filter(note__store=store, note__issued_on__range=(start, end),
        product__isnull=False).exclude(note__status=CreditNote.STATUS_VOID)
    if filters["channel"]:
        returns = returns.filter(note__invoice__order__channel=filters["channel"])
    if filters["categories"] is not None:
        returns = returns.filter(product__category_id__in=filters["categories"])
    if filters["product"]:
        returns = returns.filter(product_id=filters["product"])
    if filters["variant"]:
        returns = returns.filter(variant_id=filters["variant"])
    if filters["q"]:
        from django.db.models import Q
        returns = returns.filter(Q(product__name__icontains=filters["q"]) | Q(product__sku__icontains=filters["q"])
            | Q(variant__sku__icontains=filters["q"]))
    returns = _narrow(returns, filters, "note__invoice__")
    for qty, factor, product_id, variant_id, attrs, v_name, group, p_size, p_colour, o_province, b_province, o_city, b_city, address in \
            returns.values_list("quantity", "unit_factor", "product_id", "variant_id", "variant__attributes",
            "variant__name", "variant__group__name", "product__size", "product__color",
            "note__invoice__order__province", "note__invoice__order__channel_order__buyer__province",
            "note__invoice__order__city", "note__invoice__order__channel_order__buyer__city", "note__invoice__buyer_address"):
        lives = _where(o_province or b_province, o_city or b_city, address)
        if not _keep({"colour": colour_of(attrs, group, v_name, p_colour), "size": size_of(attrs, v_name, p_size),
                "province": lives[0], "city": lives[1]},
                colour, size, province, city) or not _attr_ok(
                {"extra": _extras(attrs)}, attribute):
            continue
        units = (qty or 0) * (factor or 1)
        key = ("v", variant_id) if variant_id else ("p", product_id)
        if key in variants:
            variants[key]["returned"] += units
        returned_total += units

    total = {k: sum((v[k] for v in variants.values()), ZERO) for k in SUMS}
    stock = _stock(store, [k for k, v in variants.items() if v["units"]])
    sold = [(k, v) for k, v in variants.items() if v["units"]]
    sold.sort(key=lambda kv: (-kv[1][weight], -kv[1]["units"]))
    top_value = max((v[weight] for _k, v in sold), default=0)
    rows = []
    for rank, (key, v) in enumerate(sold, 1):
        x = info[key]
        on_hand = stock.get(key)
        daily = v["units"] / span
        rows.append({"rank": rank, "key": f"{key[0]}{key[1]}", "product": x["product"], "product_id": x["product_id"],
            "sku": x["sku"], "colour": x["colour"], "size": x["size"], "is_variant": key[0] == "v",
            "name": variant_name(x), "variant_id": x["variant_id"],
            "units": v["units"], "revenue": v["revenue"], "cost": v["cost"], "profit": v["profit"],
            "margin": _pct(v["profit"], v["revenue"]) if v["revenue"] else None, "no_cost": v["no_cost"],
            "invoices": len(v["invoices"]), "returned": v["returned"],
            "avg_price": (v["revenue"] / v["units"]).quantize(Decimal(1), rounding=ROUND_HALF_UP),
            "share": _pct(v[weight], total[weight]), "bar": _bar(v[weight], top_value),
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
        cumulative += r[weight]
        top80 += 1

    product_names = {x["product_id"]: x["product"] for x in lines}
    breakdowns = {
        "size": _breakdown({k: v for k, v in cut["size"].items() if k != NO_SIZE}, weight, lambda k: k),
        "colour": _breakdown({k: v for k, v in cut["colour"].items() if k != NO_COLOUR}, weight, lambda k: k),
        "product": _breakdown(cut["product"], weight, lambda k: product_names.get(k, "-")),
        "channel": _breakdown(cut["channel"], weight, lambda k: names.get(k, k or "Lainnya")),
        "province": _breakdown(cut["province"], weight, lambda k: k),
        "city": _breakdown(cut["city"], weight, lambda k: k),
        "category": _breakdown(cut["category"], weight, lambda k: category_names.get(k, NO_CATEGORY)),
        "buyer": _breakdown(cut["buyer"], weight, lambda k: buyer_names.get(k, NO_BUYER)),
    }
    breakdowns["size"]["missing"] = cut["size"][NO_SIZE]["units"] if NO_SIZE in cut["size"] else ZERO
    breakdowns["colour"]["missing"] = cut["colour"][NO_COLOUR]["units"] if NO_COLOUR in cut["colour"] else ZERO
    extra_cards = []
    for k in sorted(extra_cut, key=lambda k: -sum(v["units"] for v in extra_cut[k].values()))[:EXTRA_CARDS]:
        b = _breakdown(extra_cut[k], weight, lambda key: key.partition("=")[2])
        b["missing"] = total_units_of(lines) - sum((v["units"] for v in extra_cut[k].values()), ZERO)
        extra_cards.append({"name": k, "b": b, "dim": f"a:{k}"})
    size_split = dict(breakdowns["size"], all=sorted(breakdowns["size"]["all"], key=lambda r: size_order(r["key"])))
    for r in breakdowns["buyer"]["all"]:
        r["invoices"] = len(buyer_invoices[r["key"]])
        r["filter"] = "" if r["label"] == NO_BUYER else r["label"]
        r["last"] = buyer_last.get(r["key"])
        r["customer_id"] = r["key"][1:] if r["key"].startswith("c") else ""
    named = [k for k in buyer_invoices if buyer_names.get(k) != NO_BUYER]
    buyers = len(named)
    repeat = sum(1 for k in named if len(buyer_invoices[k]) > 1)

    sizes = sorted({s for c in matrix.values() for s in c}, key=size_order)
    colours = sorted(matrix, key=lambda c: -sum(cell[weight] for cell in matrix[c].values()))[:MATRIX_COLOURS]
    row_field = _axis_detail(rows_axis, "")[0] if rows_axis else ""
    col_field = _axis_detail(cols_axis, "")[0] if cols_axis else ""
    peak = max((matrix[c][s][weight] for c in colours for s in sizes), default=0) or 1
    grid = [{"colour": c, "total": sum((matrix[c][s][weight] for s in sizes), ZERO), "dv": _axis_detail(rows_axis, c)[1],
        "cells": [{"size": s, "dv": _axis_detail(cols_axis, s)[1], "value": matrix[c][s][weight], "short": _short(matrix[c][s][weight], measure),
            "units": matrix[c][s]["units"], "revenue": matrix[c][s]["revenue"], "profit": matrix[c][s]["profit"],
            "level": 0 if not matrix[c][s][weight] else max(1, min(5, math.ceil(float(matrix[c][s][weight] / peak) * 5)))}
            for s in sizes]} for c in colours]
    best_cell = max(((c["colour"], cell) for c in grid for cell in c["cells"]), key=lambda t: t[1]["value"],
        default=None)

    columns = buckets(start, end, grain)
    series_peak = max((series[b][weight] for b in columns), default=0) or 1
    step = max(1, math.ceil(len(columns) / 12))
    trend = [{"tick": n % step == 0, "alt": n % (2 * step) == step, "label": bucket_label(b, grain), "value": series[b][weight],
        "units": series[b]["units"], "revenue": series[b]["revenue"], "profit": series[b]["profit"],
        "height": _bar(series[b][weight], series_peak)} for n, b in enumerate(columns)]
    best_bucket = max(trend, key=lambda r: r["value"], default=None)
    return {"start": start, "end": end, "label": label, "span": span, "measure": measure, "grain": grain,
        "grain_label": dict(GRAINS)[grain], "grain_note": grain_note,
        "colour": colour, "size": size, "product_id": filters["product"],
        "product_name": product_names.get(filters["product"]) if filters["product"] else "",
        "variant": filters["variant"], "variant_label": variant_name(lines[0]) if filters["variant"] and lines else "",
        "measure_label": dict(MEASURES)[measure], "measure_word": WORDS[measure],
        "units": total["units"], "revenue": total["revenue"], "cost": total["cost"], "profit": total["profit"],
        "margin": _pct(total["profit"], total["revenue"]) if total["revenue"] else None, "no_cost": no_cost,
        "value": total[weight], "invoices": len(invoices),
        "buyers": buyers, "repeat": repeat, "repeat_pct": _pct(repeat, buyers),
        "basket": (total["revenue"] / len(invoices)).quantize(Decimal(1), rounding=ROUND_HALF_UP) if invoices else ZERO,
        "changes": {"units": _delta(total["units"], previous_total["units"]),
            "revenue": _delta(total["revenue"], previous_total["revenue"]),
            "profit": _delta(total["profit"], previous_total["profit"]),
            "invoices": _delta(len(invoices), len(previous_invoices))},
        "top_variants": rows[:TOP_LIST],
        "variants": len(rows), "returned": returned_total,
        "return_pct": _pct(returned_total, total["units"]),
        "avg_price": (total["revenue"] / total["units"]).quantize(Decimal(1), rounding=ROUND_HALF_UP)
            if total["units"] else ZERO,
        "change": _delta(total[weight], previous_total[weight]), "previous": previous_total[weight],
        "top": rows[0] if rows else None, "top80": top80, "rows": shown, "more": max(0, len(listed) - len(shown)),
        "all_rows": listed, "listed": len(listed), "stock_state": filters["stock"],
        "colour_choices": colour_choices, "size_choices": size_choices, "province": province, "city": city,
        "picks": _choices(every, weight, colour, size, province, city),
        "province_choices": province_choices, "product_choices": _product_choices(store, start, end, filters),
        "active": _active(params, filters, colour, size), "breakdowns": breakdowns, "sizes": sizes, "grid": grid,
        "grid_more": max(0, len(matrix) - len(colours)),
        "best_cell": {"colour": best_cell[0], **best_cell[1]} if best_cell and best_cell[1]["value"] else None,
        "size_split": size_split, "extra_cards": extra_cards, "attribute": "=".join(attribute) if attribute else "",
        "attribute_label": ": ".join(attribute) if attribute else "", "attribute_choices": attribute_choices,
        "axes": axes, "rows_axis": rows_axis, "cols_axis": cols_axis, "rows_label": axis_names[rows_axis],
        "cols_label": axis_names[cols_axis],
        "matrix_set": f"{row_field},{col_field}" if row_field and col_field and row_field != col_field else "",
        "row_field": row_field, "col_field": col_field,
        "has_variants": any(x["variant_id"] for x in lines),
        "has_colour": bool(breakdowns["colour"]["count"]), "has_size": bool(breakdowns["size"]["count"]),
        "trend": trend, "trend_peak": max((t["value"] for t in trend), default=0),
        "best_bucket": best_bucket if best_bucket and best_bucket["value"] else None,
        "slow": [r for r in rows if r["low"]][:5],
        "first_sale": not rows and not _ever_sold(store),
        "findings": _findings(rows, breakdowns, total, previous_total, measure, label, buyers, repeat, no_cost),
        "losing": sorted((r for r in rows if r["profit"] < 0 and r["no_cost"] < r["units"]),
            key=lambda r: r["profit"])[:6]}


def total_units_of(lines):
    return sum((x["units"] for x in lines), ZERO)


def _money(value):
    """"Rp12,5 jt" / "Rp850 rb" for a sentence (the tiles carry the exact figure)."""
    value = Decimal(value or 0)
    if abs(value) >= 1_000_000_000:
        return "Rp" + f"{value / 1_000_000_000:.1f}".replace(".", ",") + " M"
    if abs(value) >= 1_000_000:
        return "Rp" + f"{value / 1_000_000:.1f}".replace(".", ",") + " jt"
    return "Rp" + f"{value / 1_000:.0f}" + " rb"


def _findings(rows, breakdowns, total, previous, measure, label, buyers, repeat, no_cost):
    """Up to six plain sentences a shop owner reads first: what sold most, where, to whom, what needs doing."""
    out = []
    weight = WEIGHTS[measure]

    def amount(row):
        if measure == "unit":
            return f"{row['units']:,.0f}".replace(",", ".") + " unit"
        return _money(row[weight]) + (" laba" if measure == "laba" else "")

    change = _delta(total["revenue"], previous["revenue"])
    if change is not None:
        word = "naik" if change >= 0 else "turun"
        out.append(("up" if change >= 0 else "down",
            (f"Omzet {label.lower()} {word} {abs(change):.0f}% dibanding periode sebelumnya "
            f"({_money(previous['revenue'])} → {_money(total['revenue'])}).")))
    product = breakdowns["product"]["rows"][:1]
    if product:
        p = product[0]
        out.append(("best", f"Produk paling laku: {p['label']}, {amount(p)} ({p['share']:.0f}% dari semuanya)."))
    if rows and rows[0]["is_variant"]:
        v = rows[0]
        out.append(("best", f"Varian paling laku: {v['name']} ({v['product']}), {amount(v)}."))
    for dim, text in (("size", "Ukuran paling dicari"), ("channel", "Channel terbesar")):
        b = sorted(breakdowns[dim]["rows"], key=lambda r: -r["value"])[:1]
        if b and breakdowns[dim]["count"] > 1:
            out.append(("info", f"{text}: {b[0]['label']} ({b[0]['share']:.0f}%)."))
    if buyers:
        out.append(("info", f"{buyers} pembeli bernama; {repeat} di antaranya belanja lebih dari sekali."))
    losing = sum(1 for r in rows if r["profit"] < 0 and r["no_cost"] < r["units"])
    if losing:
        out.append(("warn", f"{losing} varian terjual di bawah harga pokoknya. Lihat 'Untung atau rugi'."))
    low = sum(1 for r in rows if r["low"])
    if low:
        out.append(("warn", f"{low} varian laku stoknya tinggal kurang dari {LOW_DAYS} hari."))
    if no_cost:
        out.append(("warn", f"{no_cost:,.0f}".replace(",", ".") + " unit terjual tanpa harga pokok, jadi labanya "
            "belum bisa dihitung. Isi harga pokok di produknya."))
    return out[:7]


def _active(params, f, colour, size):
    """How many filters narrow the dashboard beyond period, measure and grain (the filter card's "n saringan")."""
    return sum(bool(v) for v in (f["channel"], f["q"], params.get("kategori"), f["product"], f["buyer"],
        f["warehouse"], f["kind"], f["stock"], f["province"], f["city"], f["variant"], colour, size, _attribute(params)))


def _short(value, measure):
    """A matrix cell's figure: units as a whole number, omzet in millions ("11,2 jt") so the cell stays narrow."""
    if not value:
        return ""
    if measure == "unit":
        return f"{value:,.0f}".replace(",", ".")
    if abs(value) >= 1_000_000:
        return f"{value / 1_000_000:.1f}".replace(".", ",") + " jt"
    return f"{value / 1_000:.0f} rb"


def _bar(part, whole):
    """A bar's width in percent: never negative (a variant sold at a loss has an empty bar, its figure says why)."""
    return max(0.0, _pct(part, whole)) if whole and whole > 0 else 0.0


def _pct(part, whole):
    return float(Decimal(part) * 100 / Decimal(whole)) if whole else 0.0


def _breakdown(table, weight, name):
    rows = [{"key": k, "label": name(k), "units": v["units"], "revenue": v["revenue"], "profit": v["profit"],
        "value": v[weight]}
        for k, v in table.items() if v["units"]]
    rows.sort(key=lambda r: -r["value"])
    whole = sum((r["value"] for r in rows), ZERO)
    peak = rows[0]["value"] if rows else 0
    for r in rows:
        r["share"], r["bar"] = _pct(r["value"], whole), _bar(r["value"], peak)
    return {"rows": rows[:BREAKDOWN_ROWS], "all": rows, "more": max(0, len(rows) - BREAKDOWN_ROWS), "count": len(rows)}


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
