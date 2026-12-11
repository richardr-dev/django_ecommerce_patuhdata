"""Kurva ukuran & ukuran putus: the fashion buyer's view of sizes, for anything sold in sizes (shoes 36-45,
clothes S-XXL, trousers 28-34, also 250 g / 1 kg).

An *artikel* is one product in one colour (Sepatu Kets Hitam): shoes and clothes are bought, displayed and run
out per artikel, so every figure here is per artikel. Read under the Dasbor analisis's filters, from the same
invoice lines (`dashboard`), with today's free stock per size (``ProductVariant.stock - reserved``):

- **Kurva ukuran**: each size's share of the artikel's units sold in the period, turned into a *seri* (a size run
  pack of N pieces, 12 by default) by largest remainder: 39:1 · 40:2 · 41:3 · 42:3 · 43:2 · 44:1. Sizes that sold
  nothing get 0. Fewer than `MIN_UNITS` sold is marked as too little to trust.
- **Sell-through**: sold ÷ (sold + free stock now), per size and per artikel.
- **Ukuran putus** (broken size run): a size with no free stock that sold in the period while the artikel still
  has stock in other sizes. The buyer who wants that size walks away, so its share of the artikel's sales is the
  share at risk, and the artikel is listed, biggest risk first.

Reads only."""
import datetime
from collections import defaultdict
from decimal import Decimal

from .size_analysis import NO_COLOUR, NO_SIZE, colour_of, period, size_of, size_order

SERIES = (6, 12, 24)
DEFAULT_SERI = 12
MIN_UNITS = 6
SHOWN = 8


def seri(shares, pieces):
    """Split `pieces` over sizes by their share (largest remainder, ties to the bigger share): {size: pieces}."""
    total = sum(shares.values())
    if not total or not pieces:
        return {k: 0 for k in shares}
    exact = {k: Decimal(v) * pieces / total for k, v in shares.items()}
    out = {k: int(v) for k, v in exact.items()}
    left = pieces - sum(out.values())
    for k in sorted(exact, key=lambda k: (-(exact[k] - out[k]), -shares[k]))[:left]:
        out[k] += 1
    return out


def _seri_param(params):
    try:
        value = int(params.get("seri") or DEFAULT_SERI)
    except (TypeError, ValueError):
        return DEFAULT_SERI
    return value if value in SERIES else DEFAULT_SERI


def _sold_lines(store, params, today):
    """The Dasbor's lines under every filter it has (period, channel, category, product, search, buyer, gudang,
    mitra, warna, ukuran, provinsi, atribut, varian), only lines of a size."""
    from . import dashboard
    start, end, label = period(params, today)
    filters = dashboard._filters(store, params)
    colour, size = (params.get("warna") or "").strip(), (params.get("ukuran") or "").strip()
    attribute = dashboard._attribute(params)
    rows = dashboard._narrow(dashboard._lines(store, start, end, filters), filters, "invoice__").values_list(
        *dashboard.FIELDS)
    lines = []
    for row in rows:
        x = dashboard._read(row)
        if (x["variant_id"] and x["size"] != NO_SIZE and dashboard._keep(x, colour, size, filters["province"])
                and dashboard._attr_ok(x, attribute)
                and (not filters["variant"] or x["variant_id"] == filters["variant"])):
            lines.append(x)
    return lines, start, end, label


def build(store, params, today=None):
    from apps.catalog.models import ProductVariant
    today = today or datetime.date.today()
    pieces = _seri_param(params)
    lines, start, end, label = _sold_lines(store, params, today)
    sold = defaultdict(lambda: defaultdict(lambda: {"units": Decimal(0), "revenue": Decimal(0)}))
    names = {}
    for x in lines:
        cell = sold[(x["product_id"], x["colour"])][x["size"]]
        cell["units"] += x["units"]
        cell["revenue"] += x["revenue"]
        names[x["product_id"]] = x["product"]
    # every size the artikel is offered in now, so a size that sold nothing or ran out is in its run too
    stock = defaultdict(dict)
    for v in ProductVariant.objects.filter(product__store=store, product_id__in=names, is_active=True).select_related(
            "group", "product"):
        key = (v.product_id, colour_of(v.attributes, v.group.name if v.group else "", v.name, v.product.color))
        if key in sold:
            size = size_of(v.attributes, v.name, v.product.size)
            if size != NO_SIZE:
                stock[key][size] = stock[key].get(size, 0) + max(v.stock - v.reserved, 0)
    articles = []
    for key, per_size in sold.items():
        product_id, colour = key
        units = sum(c["units"] for c in per_size.values())
        if not units:
            continue
        held = stock.get(key, {})
        sizes = sorted(set(per_size) | set(held), key=size_order)
        plan = seri({s: per_size[s]["units"] if s in per_size else 0 for s in sizes}, pieces)
        rows = []
        for s in sizes:
            n = per_size[s]["units"] if s in per_size else Decimal(0)
            free = held.get(s)
            rows.append({"size": s, "units": n, "share": float(n / units * 100), "stock": free,
                "sell_through": float(n / (n + free) * 100) if free is not None and n + free else None,
                "seri": plan[s], "out": free is not None and free <= 0})
        on_hand = sum(v for v in held.values())
        broken = [r for r in rows if r["out"] and r["units"]] if on_hand else []
        peak = max((r["share"] for r in rows), default=0) or 1
        for r in rows:
            r["bar"] = round(r["share"] / peak * 100, 1)
        articles.append({
            "product_id": product_id, "product": names[product_id],
            "colour": "" if colour == NO_COLOUR else colour,
            "label": names[product_id] if colour == NO_COLOUR else f"{names[product_id]} · {colour}",
            "units": units, "revenue": sum(c["revenue"] for c in per_size.values()), "stock": on_hand,
            "sell_through": float(units / (units + on_hand) * 100) if units + on_hand else None,
            "sizes": rows, "few": units < MIN_UNITS,
            "seri_text": " · ".join(f'{r["size"]}:{r["seri"]}' for r in rows if r["seri"]),
            "broken": broken, "broken_text": ", ".join(r["size"] for r in broken),
            "at_risk": sum(r["share"] for r in broken),
            "detail": "produk,warna" if colour != NO_COLOUR else "produk",
            "detail_value": f"{product_id}|{colour}" if colour != NO_COLOUR else str(product_id)})
    articles.sort(key=lambda a: (-a["units"], a["label"].lower()))
    broken = sorted((a for a in articles if a["broken"]), key=lambda a: (-a["at_risk"] * float(a["units"]),
        a["label"].lower()))
    units = sum(a["units"] for a in articles)
    on_hand = sum(a["stock"] for a in articles)
    return {"start": start, "end": end, "label": label, "seri": pieces, "series": SERIES, "articles": articles,
        "shown": articles[:SHOWN], "broken": broken, "broken_shown": broken[:SHOWN],
        "count": len(articles), "units": units, "stock": on_hand,
        "sell_through": float(units / (units + on_hand) * 100) if units + on_hand else None}


def for_product(data, product_id, colour=""):
    """The artikel rows of one product (one colour when given), for its side panel."""
    return [a for a in data["articles"] if a["product_id"] == product_id and (not colour or a["colour"] == colour)]
