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

from apps.tax.models import CreditNote, CreditNoteItem

from .size_analysis import (
    GRAINS,
    MAX_DAYS,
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
    "invoice__order__customer_id", "invoice__order__customer__name", "product__category_id", "product__category__name")
MEASURES = [("unit", "Unit terjual"), ("omzet", "Omzet"), ("laba", "Laba kotor")]
WEIGHTS = {"unit": "units", "omzet": "revenue", "laba": "profit"}
WORDS = {"unit": "unit", "omzet": "omzet", "laba": "laba kotor"}
NO_PROVINCE = "Tanpa provinsi"
NO_CATEGORY = "Tanpa kategori"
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
        "stock": _choice(params.get("stok"), STOCK_STATES, ""), "province": (params.get("provinsi") or "").strip()}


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
        category_id, category_name) = row
    buyer = (customer_name or buyer_name or "").strip()
    return {"day": day, "invoice": invoice_id, "units": (qty or 0) * (factor or 1), "revenue": total or ZERO,
        "product_id": product_id, "variant_id": variant_id, "product": p_name, "sku": v_sku or p_sku or "",
        "size": size_of(attrs, v_name, p_size), "colour": colour_of(attrs, group, v_name, p_colour),
        "channel": channel or "", "order": order_id,
        "province": _province(province or buyer_province),
        "buyer": f"c{customer_id}" if customer_id else (buyer.lower() or "-"), "buyer_name": buyer or NO_BUYER,
        "category": category_id or 0, "category_name": category_name or NO_CATEGORY}


def _ever_sold(store):
    """Whether the company has issued any sale at all: a new client gets a start guide, not "change the filter"."""
    from apps.tax.models import Invoice, InvoiceItem
    return InvoiceItem.objects.filter(invoice__store=store, product__isnull=False).exclude(
        invoice__status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exists()


def _province(text):
    """One spelling per province whatever case the order or marketplace wrote ("DKI JAKARTA", "dki jakarta")."""
    name = " ".join((text or "").split()).title()
    for short in ("Dki", "Di"):
        if name.startswith(short + " "):
            name = short.upper() + name[len(short):]
    return name or NO_PROVINCE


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


def _keep(line, colour, size, province=""):
    return ((not colour or line["colour"] == colour) and (not size or line["size"] == size)
        and (not province or line.get("province") == province))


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
    province = filters["province"]

    every = [_read(r) for r in _narrow(_lines(store, start, end, filters), filters, "invoice__").values_list(*FIELDS)]
    colour_choices = sorted({x["colour"] for x in every if _keep(x, "", "", province)}, key=str.lower)
    size_choices = sorted({x["size"] for x in every if _keep(x, "", "", province)}, key=size_order)
    province_choices = sorted({x["province"] for x in every if _keep(x, colour, size)},
        key=lambda p: (p == NO_PROVINCE, p.lower()))
    lines = _with_cost([x for x in every if _keep(x, colour, size, province)])
    before = [_read(r) for r in _narrow(_lines(store, start - datetime.timedelta(days=span),
        start - datetime.timedelta(days=1), filters), filters, "invoice__").values_list(*FIELDS)]
    before = _with_cost([x for x in before if _keep(x, colour, size, province)])

    variants = defaultdict(lambda: {**_sums(), "invoices": set(), "previous": ZERO, "returned": ZERO,
        "no_cost": ZERO})
    info = {}
    cut = {dim: defaultdict(_sums) for dim in ("size", "colour", "product", "channel", "province", "category",
        "buyer")}
    buyer_invoices = defaultdict(set)
    buyer_names, category_names, buyer_last = {}, {}, {}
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
                ("channel", x["channel"]), ("province", x["province"]), ("category", x["category"]),
                ("buyer", x["buyer"])):
            _add(cut[dim][value], x)
        buyer_invoices[x["buyer"]].add(x["invoice"])
        buyer_last[x["buyer"]] = max(buyer_last.get(x["buyer"], x["day"]), x["day"])
        buyer_names.setdefault(x["buyer"], x["buyer_name"])
        category_names.setdefault(x["category"], x["category_name"])
        _add(matrix[x["colour"]][x["size"]], x)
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
    if filters["q"]:
        from django.db.models import Q
        returns = returns.filter(Q(product__name__icontains=filters["q"]) | Q(product__sku__icontains=filters["q"])
            | Q(variant__sku__icontains=filters["q"]))
    returns = _narrow(returns, filters, "note__invoice__")
    for qty, factor, product_id, variant_id, attrs, v_name, group, p_size, p_colour, o_province, b_province in \
            returns.values_list("quantity", "unit_factor", "product_id", "variant_id", "variant__attributes",
            "variant__name", "variant__group__name", "product__size", "product__color",
            "note__invoice__order__province", "note__invoice__order__channel_order__buyer__province"):
        if not _keep({"colour": colour_of(attrs, group, v_name, p_colour), "size": size_of(attrs, v_name, p_size),
                "province": _province(o_province or b_province)}, colour, size, province):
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
        "size": _breakdown(cut["size"], weight, lambda k: k),
        "colour": _breakdown(cut["colour"], weight, lambda k: k),
        "product": _breakdown(cut["product"], weight, lambda k: product_names.get(k, "-")),
        "channel": _breakdown(cut["channel"], weight, lambda k: names.get(k, k or "Lainnya")),
        "province": _breakdown(cut["province"], weight, lambda k: k),
        "category": _breakdown(cut["category"], weight, lambda k: category_names.get(k, NO_CATEGORY)),
        "buyer": _breakdown(cut["buyer"], weight, lambda k: buyer_names.get(k, NO_BUYER)),
    }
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
    peak = max((matrix[c][s][weight] for c in colours for s in sizes), default=0) or 1
    grid = [{"colour": c, "total": sum((matrix[c][s][weight] for s in sizes), ZERO),
        "cells": [{"size": s, "value": matrix[c][s][weight], "short": _short(matrix[c][s][weight], measure),
            "units": matrix[c][s]["units"], "revenue": matrix[c][s]["revenue"], "profit": matrix[c][s]["profit"],
            "level": 0 if not matrix[c][s][weight] else max(1, min(5, math.ceil(float(matrix[c][s][weight] / peak) * 5)))}
            for s in sizes]} for c in colours]
    best_cell = max(((c["colour"], cell) for c in grid for cell in c["cells"]), key=lambda t: t[1]["value"],
        default=None)

    columns = buckets(start, end, grain)
    series_peak = max((series[b][weight] for b in columns), default=0) or 1
    step = max(1, math.ceil(len(columns) / 12))
    trend = [{"tick": n % step == 0, "label": bucket_label(b, grain), "value": series[b][weight],
        "units": series[b]["units"], "revenue": series[b]["revenue"], "profit": series[b]["profit"],
        "height": _bar(series[b][weight], series_peak)} for n, b in enumerate(columns)]
    best_bucket = max(trend, key=lambda r: r["value"], default=None)
    return {"start": start, "end": end, "label": label, "span": span, "measure": measure, "grain": grain,
        "grain_label": dict(GRAINS)[grain], "grain_note": grain_note,
        "colour": colour, "size": size, "product_id": filters["product"],
        "product_name": product_names.get(filters["product"]) if filters["product"] else "",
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
        "colour_choices": colour_choices, "size_choices": size_choices, "province": province,
        "province_choices": province_choices, "product_choices": _product_choices(store, start, end, filters),
        "active": _active(params, filters, colour, size), "breakdowns": breakdowns, "sizes": sizes, "grid": grid,
        "grid_more": max(0, len(matrix) - len(colours)),
        "best_cell": {"colour": best_cell[0], **best_cell[1]} if best_cell and best_cell[1]["value"] else None,
        "size_split": size_split, "trend": trend, "trend_peak": max((t["value"] for t in trend), default=0),
        "best_bucket": best_bucket if best_bucket and best_bucket["value"] else None,
        "slow": [r for r in rows if r["low"]][:5],
        "first_sale": not rows and not _ever_sold(store),
        "findings": _findings(rows, breakdowns, total, previous_total, measure, label, buyers, repeat, no_cost),
        "losing": sorted((r for r in rows if r["profit"] < 0 and r["no_cost"] < r["units"]),
            key=lambda r: r["profit"])[:6]}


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
        out.append(("best", f"Varian paling laku: {v['colour']} ukuran {v['size']} ({v['product']}), {amount(v)}."))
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
        f["warehouse"], f["kind"], f["stock"], f["province"], colour, size))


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
