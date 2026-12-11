"""The Analisis pages beyond sizes: products (ABC and margin), customers (RFM and retention), busy days and
hours, and products bought together. Every page reads issued invoices of every channel (void, draft and opening
invoices out), so its figures agree with the books; nothing is booked.

* ``products``: gross profit per item from `tax.sales_detail.build(group="barang")` (the same figures as Laporan
  penjualan rinci), ranked into ABC classes by net sales (A = the items making the first 80%, B the next 15%, C the
  rest), with the change against the span before, stock on hand, days of cover, and the stock that did not sell.
* ``customers``: RFM (recency, frequency, monetary over the buyer's whole history to the end date, scored 1-5 by
  quintile) mapped to named segments, and a monthly cohort table (of the buyers whose first invoice fell in a month,
  the share who bought again n months later).
* ``timing``: invoices by weekday x hour. The hour is the marketplace's order time for an imported order, else when
  the invoice was typed, and counts only when that is on the sale's own date (an upload of last month's sheet has no
  real hour); the rest count in the weekday totals only.
* ``baskets``: pairs of products on the same invoice: how often, the share of invoices with A that also have B, and
  lift (above 1 = bought together more than chance)."""
import datetime
import math
from collections import Counter, defaultdict
from decimal import ROUND_HALF_UP, Decimal
from itertools import combinations

from django.utils import timezone

from apps.tax import sales_detail
from apps.tax.models import Invoice, InvoiceItem

from .size_analysis import MONTHS, period

ZERO = Decimal(0)
WEEKDAYS = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
ABC_LIMITS = (Decimal(80), Decimal(95))
SLOW_DAYS = 90          # cover beyond this is "lambat"


def _pct(part, whole):
    return float(Decimal(part) * 100 / Decimal(whole)) if whole else 0.0


def _delta(now, before):
    return float((Decimal(now) - Decimal(before)) * 100 / Decimal(before)) if before else None


def _invoices(store, start, end, channel=""):
    return sales_detail.invoices(store, start, end, channel=channel)


def level(value, peak):
    """0 for nothing, else 1-5 for a heatmap cell (one blue ramp)."""
    return 0 if not value or not peak else max(1, min(5, math.ceil(float(Decimal(value) / Decimal(peak)) * 5)))


# ----------------------------------------------------------------------------------------------------------------
# Products: ABC and margin

def _stock_by_key(store):
    """Units on hand now per sales_detail key: ("v", variant id) for sizes, ("p", product id) for the rest."""
    from apps.catalog.models import InventoryLevel, Product, ProductVariant
    out = {}
    with_variants = set()
    for pk, product_id, units, cost, p_cost in ProductVariant.objects.filter(product__store=store).values_list(
            "pk", "product_id", "stock", "cost_price", "product__cost_price"):
        with_variants.add(product_id)
        out[("v", pk)] = (units, cost if cost is not None else p_cost)
    held = defaultdict(int)
    for product_id, units in InventoryLevel.objects.filter(product__store=store).exclude(
            product_id__in=with_variants).values_list("product_id", "on_hand"):
        held[product_id] += units
    for pk, cost in Product.objects.filter(store=store, pk__in=held).values_list("pk", "cost_price"):
        out[("p", pk)] = (held[pk], cost)
    return out


def products(store, params, today=None):
    from apps.catalog.models import Product, ProductVariant
    today = today or timezone.localdate()
    start, end, label = period(params, today)
    span = (end - start).days + 1
    channel = params.get("channel") or ""
    report = sales_detail.build(store, start, end, group="barang", channel=channel)
    before = sales_detail.build(store, start - datetime.timedelta(days=span), start - datetime.timedelta(days=1),
        group="barang", channel=channel)
    previous = {row.key: row.net for row in before["rows"]}
    stock = _stock_by_key(store)
    q = (params.get("q") or "").strip().lower()
    goods = [row for row in report["rows"] if row.key[0] in ("v", "p") and (not q or q in row.label.lower()
        or q in (row.sub or "").lower())]
    total = sum((row.net for row in goods), ZERO)
    total_profit = sum((row.profit for row in goods), ZERO)
    rows, running = [], ZERO
    for row in sorted(goods, key=lambda r: -r.net):
        running += row.net
        cumulative = Decimal(_pct(running, total)) if total else ZERO
        before_share = Decimal(_pct(running - row.net, total)) if total else ZERO
        grade = "A" if before_share < ABC_LIMITS[0] else "B" if before_share < ABC_LIMITS[1] else "C"
        units_now, cost = stock.get(row.key, (None, None))
        daily = row.quantity / span if span else ZERO
        cover = int(units_now / daily) if units_now is not None and daily > 0 and units_now > 0 else None
        rows.append({"key": f"{row.key[0]}{row.key[1]}", "label": row.label, "sku": row.sub, "units": row.quantity,
            "net": row.net, "cogs": row.cogs, "profit": row.profit, "margin": row.margin, "returns": row.returns,
            "share": _pct(row.net, total), "cumulative": float(cumulative), "grade": grade,
            "missing_cost": row.missing_cost, "change": _delta(row.net, previous.get(row.key, ZERO)),
            "stock": units_now, "cover_days": cover, "slow": cover is not None and cover > SLOW_DAYS,
            "profit_share": _pct(row.profit, total_profit) if total_profit > 0 else 0.0})
    grade = params.get("kelas") or ""
    classes = []
    for code, text in (("A", "Andalan: 80% omzet pertama"), ("B", "Pendukung: 15% berikutnya"),
            ("C", "Ekor: 5% terakhir")):
        mine = [r for r in rows if r["grade"] == code]
        classes.append({"code": code, "text": text, "items": len(mine), "net": sum((r["net"] for r in mine), ZERO),
            "share_items": _pct(len(mine), len(rows)), "share_net": _pct(sum((r["net"] for r in mine), ZERO), total),
            "profit": sum((r["profit"] for r in mine), ZERO)})
    shown = [r for r in rows if not grade or r["grade"] == grade]
    peak = max((r["net"] for r in rows), default=ZERO) or 1
    for r in shown:
        r["bar"] = float(r["net"] / peak * 100) if r["net"] > 0 else 0.0

    # Stock that did not sell in the period (still on the shelf), valued at cost.
    sold_keys = {row.key for row in report["rows"]}
    dead, dead_value = [], ZERO
    names = {}
    variant_ids = [k[1] for k, (units, _) in stock.items() if k[0] == "v" and units > 0 and k not in sold_keys]
    product_ids = [k[1] for k, (units, _) in stock.items() if k[0] == "p" and units > 0 and k not in sold_keys]
    for pk, name, v_name, sku, active in ProductVariant.objects.filter(pk__in=variant_ids).values_list(
            "pk", "product__name", "name", "sku", "is_active"):
        names[("v", pk)] = (f"{name} · {v_name}", sku)
    for pk, name, sku in Product.objects.filter(pk__in=product_ids, is_active=True).values_list("pk", "name", "sku"):
        names[("p", pk)] = (name, sku)
    for key, (label_, sku) in names.items():
        units, cost = stock[key]
        value = (cost or ZERO) * units
        dead_value += value
        if not q or q in label_.lower() or q in (sku or "").lower():
            dead.append({"label": label_, "sku": sku, "units": units, "value": value, "no_cost": cost is None})
    dead.sort(key=lambda d: -d["value"])
    return {"start": start, "end": end, "label": label, "span": span, "rows": shown, "all": len(rows),
        "classes": classes, "grade": grade, "net": total, "profit": total_profit,
        "margin": float(total_profit * 100 / total) if total else None, "dead": dead[:50], "dead_all": dead, "dead_count": len(dead),
        "dead_value": dead_value, "missing_cost": sum(1 for r in rows if r["missing_cost"]),
        "slow": sum(1 for r in rows if r["slow"]), "units": sum((r["units"] for r in rows), ZERO)}


# ----------------------------------------------------------------------------------------------------------------
# Customers: RFM and retention

SEGMENTS = [
    # code, label, advice; the rule is in _segment
    ("juara", "Juara", "Beli baru-baru ini, sering, dan besar. Beri akses awal produk baru dan minta ulasan."),
    ("setia", "Setia", "Sering membeli. Tawarkan paket atau program poin."),
    ("potensial", "Potensial setia", "Baru-baru ini membeli lebih dari sekali. Dorong pembelian berikutnya."),
    ("baru", "Pembeli baru", "Baru sekali membeli, baru-baru ini. Sapa dan beri alasan kembali."),
    ("perhatian", "Perlu perhatian", "Dulu cukup aktif, mulai jarang. Kirim penawaran terbatas."),
    ("berisiko", "Berisiko pergi", "Dulu sering dan besar, sudah lama tidak membeli. Hubungi secara pribadi."),
    ("tidur", "Tertidur", "Jarang dan sudah lama. Ingatkan dengan promo."),
    ("hilang", "Hilang", "Lama sekali tidak membeli. Coba sekali lagi, lalu jangan dikejar."),
]


def _quintile(values, value, reverse=False):
    """Score 1-5: where ``value`` falls among ``values`` (sorted ascending), 5 = best."""
    if not values:
        return 1
    below = sum(1 for v in values if v < value)
    score = 1 + min(4, int(below * 5 / len(values)))
    return 6 - score if reverse else score


def _segment(r, f, m):
    if r >= 4 and f >= 4:
        return "juara"
    if f >= 4 and r >= 3:
        return "setia"
    if r >= 4 and f >= 2:
        return "potensial"
    if r >= 4:
        return "baru"
    if r == 3:
        return "perhatian"
    if r <= 2 and (f >= 3 or m >= 4):
        return "berisiko"
    if r == 2:
        return "tidur"
    return "hilang"


def _buyer(customer_id, name):
    return ("c", customer_id) if customer_id else ("n", (name or "").strip().lower())


def customers(store, params, today=None):
    today = today or timezone.localdate()
    start, end, label = period(params, today)
    channel = params.get("channel") or ""
    history = Invoice.objects.filter(store=store, issued_on__lte=end).exclude(
        status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exclude(order__order_type="opening")
    if channel:
        history = history.filter(order__channel=channel)
    buyers = defaultdict(lambda: {"first": None, "last": None, "count": 0, "value": ZERO, "name": "",
        "customer_id": None, "phone": "", "months": set(), "in_period": ZERO})
    for customer_id, name, c_name, phone, day, total in history.values_list("order__customer_id", "buyer_name",
            "order__customer__name", "order__customer__phone", "issued_on", "total"):
        b = buyers[_buyer(customer_id, c_name or name)]
        b["first"] = day if b["first"] is None or day < b["first"] else b["first"]
        b["last"] = day if b["last"] is None or day > b["last"] else b["last"]
        b["count"] += 1
        b["value"] += total or ZERO
        b["name"] = c_name or name or b["name"]
        b["customer_id"], b["phone"] = customer_id, phone or b["phone"]
        b["months"].add((day.year, day.month))
        if day >= start:
            b["in_period"] += total or ZERO
    named = {k: v for k, v in buyers.items() if v["name"]}
    recency = sorted((end - b["last"]).days for b in named.values())
    frequency = sorted(b["count"] for b in named.values())
    monetary = sorted(b["value"] for b in named.values())
    segments = {code: {"code": code, "label": text, "advice": advice, "buyers": [], "value": ZERO}
        for code, text, advice in SEGMENTS}
    for b in named.values():
        r = _quintile(recency, (end - b["last"]).days, reverse=True)
        f = _quintile(frequency, b["count"])
        m = _quintile(monetary, b["value"])
        code = _segment(r, f, m)
        b.update({"r": r, "f": f, "m": m, "segment": code, "days": (end - b["last"]).days,
            "avg": (b["value"] / b["count"]).quantize(Decimal(1), rounding=ROUND_HALF_UP)})
        segments[code]["buyers"].append(b)
        segments[code]["value"] += b["value"]
    total_value = sum((b["value"] for b in named.values()), ZERO)
    chosen = params.get("segmen") or ""
    table = []
    for seg in segments.values():
        seg["count"] = len(seg["buyers"])
        seg["share"] = _pct(seg["count"], len(named))
        seg["value_share"] = _pct(seg["value"], total_value)
        seg["buyers"].sort(key=lambda b: -b["value"])
        table.append(seg)
    listed = (segments[chosen]["buyers"] if chosen in segments else
        sorted(named.values(), key=lambda b: -b["value"]))[:100]
    active = [b for b in named.values() if b["last"] >= start]
    repeat = [b for b in active if b["count"] > 1]
    return {"start": start, "end": end, "label": label, "segments": table, "chosen": chosen,
        "chosen_label": segments[chosen]["label"] if chosen in segments else "", "listed": listed,
        "buyers": len(named), "active": len(active), "repeat_pct": _pct(len(repeat), len(active)),
        "new": sum(1 for b in active if b["first"] >= start), "value": total_value,
        "cohorts": _cohorts(named.values(), end)}


def _cohorts(buyers, end, months=12):
    """Rows of first-purchase month (the last ``months``), each with the share buying again 1..n months later."""
    def index(year, month):
        return year * 12 + month - 1
    last = index(end.year, end.month)
    groups = defaultdict(list)
    for b in buyers:
        first = index(b["first"].year, b["first"].month)
        if last - first < months:
            groups[first].append({index(y, m) for y, m in b["months"]})
    rows = []
    for first in range(last - months + 1, last + 1):
        members = groups.get(first, [])
        cells = []
        for offset in range(1, last - first + 1):
            back = sum(1 for seen in members if first + offset in seen)
            pct = _pct(back, len(members))
            cells.append({"offset": offset, "pct": pct, "count": back, "level": level(pct, 50) if back else 0})
        rows.append({"label": f"{MONTHS[first % 12]} {first // 12}", "size": len(members), "cells": cells})
    return {"rows": rows, "offsets": list(range(1, months))}


# ----------------------------------------------------------------------------------------------------------------
# Busy days and hours

def timing(store, params, today=None):
    today = today or timezone.localdate()
    start, end, label = period(params, today)
    measure = "omzet" if params.get("ukur") == "omzet" else "invoice"
    grid = [[ZERO] * 24 for _ in range(7)]
    by_day = [[ZERO, 0] for _ in range(7)]
    by_hour = [ZERO] * 24
    timed = untimed = 0
    for day, imported, placed, typed, total in _invoices(store, start, end, params.get("channel") or "").values_list(
            "issued_on", "order__channel_order__id", "order__created_at", "created_at", "total"):
        value = (total or ZERO) if measure == "omzet" else Decimal(1)
        by_day[day.weekday()][0] += total or ZERO
        by_day[day.weekday()][1] += 1
        # A marketplace order keeps the marketplace's order time; any other sale gets 12:00 on its date, so its hour
        # is when the invoice was typed, if that was on the day of the sale.
        created = placed if imported else typed
        local = timezone.localtime(created) if created else None
        if local and local.date() == day:
            grid[day.weekday()][local.hour] += value
            by_hour[local.hour] += value
            timed += 1
        else:
            untimed += 1
    peak = max((v for row in grid for v in row), default=ZERO)
    rows = [{"day": WEEKDAYS[i], "cells": [{"hour": h, "value": v, "level": level(v, peak)}
        for h, v in enumerate(grid[i])], "total": sum(grid[i], ZERO)} for i in range(7)]
    day_peak = max((d[0] if measure == "omzet" else d[1] for d in by_day), default=0) or 1
    days = [{"day": WEEKDAYS[i], "revenue": d[0], "count": d[1],
        "bar": _pct(d[0] if measure == "omzet" else d[1], day_peak)} for i, d in enumerate(by_day)]
    hour_peak = max(by_hour) or 1
    hours = [{"hour": h, "value": v, "bar": _pct(v, hour_peak)} for h, v in enumerate(by_hour)]
    best_day = max(days, key=lambda d: d["revenue"] if measure == "omzet" else d["count"]) if any(
        d["count"] for d in days) else None
    best_hour = max(hours, key=lambda h: h["value"]) if timed else None
    quiet = [h for h in hours if 8 <= h["hour"] <= 21]
    quiet_hour = min(quiet, key=lambda h: h["value"]) if timed else None
    return {"start": start, "end": end, "label": label, "measure": measure, "rows": rows, "days": days,
        "hours": hours, "timed": timed, "untimed": untimed, "best_day": best_day, "best_hour": best_hour,
        "quiet_hour": quiet_hour}


# ----------------------------------------------------------------------------------------------------------------
# Bought together

def baskets(store, params, today=None):
    today = today or timezone.localdate()
    start, end, label = period(params, today)
    if not any(params.get(k) for k in ("range", "date_from", "date_to")):
        start = end - datetime.timedelta(days=89)
        label = "90 hari terakhir"
    lines = InvoiceItem.objects.filter(invoice__in=_invoices(store, start, end, params.get("channel") or ""),
        product__isnull=False).values_list("invoice_id", "product_id", "product__name")
    carts, names = defaultdict(set), {}
    for invoice_id, product_id, name in lines:
        carts[invoice_id].add(product_id)
        names[product_id] = name
    singles, pairs = Counter(), Counter()
    for items in carts.values():
        singles.update(items)
        if 1 < len(items) <= 30:                           # a wholesale order of 200 lines says little
            pairs.update(combinations(sorted(items), 2))
    total = len(carts)
    multi = sum(1 for items in carts.values() if len(items) > 1)
    q = (params.get("q") or "").strip().lower()
    rows = []
    for (a, b), together in pairs.items():
        if together < 2:
            continue
        if q and q not in names[a].lower() and q not in names[b].lower():
            continue
        lift = together * total / (singles[a] * singles[b]) if singles[a] and singles[b] else 0
        rows.append({"a": names[a], "b": names[b], "together": together, "a_count": singles[a],
            "b_count": singles[b], "a_then_b": _pct(together, singles[a]), "b_then_a": _pct(together, singles[b]),
            "lift": round(lift, 1)})
    rows.sort(key=lambda r: (-r["together"], -r["lift"], r["a"]))
    return {"start": start, "end": end, "label": label, "rows": rows[:50], "pairs": len(rows), "invoices": total,
        "multi": multi, "multi_pct": _pct(multi, total), "products": len(singles)}
