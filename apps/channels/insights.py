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


# ----------------------------------------------------------------------------------------------------------------
# Forecast and restock

BASES = [(28, "4 minggu"), (56, "8 minggu"), (91, "13 minggu")]
RESTOCK_STATES = [("habis", "Habis"), ("segera", "Segera habis"), ("aman", "Aman"), ("berlebih", "Berlebih")]
OVERSTOCK_DAYS = 180


def _incoming(store):
    """Units still to arrive on open purchase orders, per sales_detail key."""
    from django.db.models import F, Sum

    from apps.accounting.models import PurchaseOrderLine
    from apps.accounting.reordering import OPEN_PO
    out = {}
    for product_id, variant_id, units in PurchaseOrderLine.objects.filter(po__store=store,
            po__status__in=OPEN_PO).values_list("product_id", "variant_id").annotate(
            n=Sum(F("quantity") - F("received_quantity"))):
        if units and units > 0:
            key = ("v", variant_id) if variant_id else ("p", product_id)
            out[key] = out.get(key, 0) + int(units)
    return out


def _int(value, default, allowed):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return value if value in allowed else default


YEAR = datetime.timedelta(days=364)          # 52 weeks: last year's same weekdays
SEASON_LIMITS = (Decimal("0.3"), Decimal(3))


def _net_by_day(store, start, end, channel):
    totals = defaultdict(lambda: ZERO)
    for day, subtotal, discount in _invoices(store, start, end, channel).values_list("issued_on", "subtotal",
            "discount"):
        totals[day] += (subtotal or ZERO) - (discount or ZERO)
    return totals


def seasonality(store, today, base, horizon, channel=""):
    """Last year's pattern, when the company has a year of history: how the ``horizon`` days after today and each of
    the next 4 weeks sold a year ago, against the ``base`` days before today a year ago. ``None`` without history.
    Ratios are clamped to 0,3-3 so one odd week a year ago cannot order ten times the stock."""
    start = today - datetime.timedelta(days=base - 1)
    if not _invoices(store, start - YEAR, today - YEAR, channel).exists():        # no sales a year ago
        return None
    monday = today - datetime.timedelta(days=today.weekday())
    last = max(today + datetime.timedelta(days=horizon), monday + datetime.timedelta(weeks=5)) - YEAR
    days = _net_by_day(store, start - YEAR, last, channel)
    base_daily = sum((v for d, v in days.items() if d <= today - YEAR), ZERO) / base
    if base_daily <= 0:
        return None

    def ratio(first, length):
        total = sum((days.get(first + datetime.timedelta(days=i), ZERO) for i in range(length)), ZERO)
        value = (total / length / base_daily).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return min(max(value, SEASON_LIMITS[0]), SEASON_LIMITS[1])
    return {"ahead": ratio(today + datetime.timedelta(days=1) - YEAR, horizon),
        "weeks": [ratio(monday + datetime.timedelta(weeks=i) - YEAR, 7) for i in range(1, 5)],
        "horizon": horizon}


def restock(store, params, today=None):
    """Sales speed per item over the last ``dasar`` days (net of returns), the day its stock (with open purchase
    orders) runs out, and what to order to cover ``lead`` days of waiting plus ``cover`` days after the goods
    arrive. Plus a weekly sales forecast for the next 4 weeks from the same base. With a year of history and
    ``musim`` on (default), both follow last year's pattern (`seasonality`): the coming days' speed is the base
    speed x last year's ratio of those days to its base."""
    today = today or timezone.localdate()
    base = _int(params.get("dasar"), 28, {b for b, _ in BASES})
    lead = _int(params.get("lead"), 14, {7, 14, 21, 30, 45, 60})
    cover = _int(params.get("cover"), 30, {14, 30, 45, 60, 90})
    channel = params.get("channel") or ""
    use_season = (params.get("musim") or "1") != "0"
    season = seasonality(store, today, base, lead + cover, channel) if use_season else None
    factor = season["ahead"] if season else Decimal(1)
    start = today - datetime.timedelta(days=base - 1)
    half = start + datetime.timedelta(days=base // 2)
    report = sales_detail.build(store, start, today, group="barang", channel=channel)
    early = {row.key: row.quantity for row in sales_detail.build(store, start, half - datetime.timedelta(days=1),
        group="barang", channel=channel)["rows"]}
    stock, incoming = _stock_by_key(store), _incoming(store)
    q = (params.get("q") or "").strip().lower()
    rows = []
    for row in report["rows"]:
        if row.key[0] not in ("v", "p") or row.quantity <= 0:
            continue
        if q and q not in row.label.lower() and q not in (row.sub or "").lower():
            continue
        speed = row.quantity / base
        ahead = speed * factor                          # the coming days' speed (last year's pattern applied)
        on_hand, cost = stock.get(row.key, (None, None))
        if on_hand is None:
            continue                                   # untracked item: nothing to run out of
        coming = incoming.get(row.key, 0)
        have = on_hand + coming
        days = int(have / ahead) if ahead else None
        need = math.ceil(ahead * (lead + cover)) - have
        first, second = early.get(row.key, ZERO), row.quantity - early.get(row.key, ZERO)
        trend = _delta(second, first) if first else None
        state = ("habis" if on_hand <= 0 and not coming else "segera" if days is not None and days < lead
            else "berlebih" if days is not None and days > OVERSTOCK_DAYS else "aman")
        rows.append({"label": row.label, "sku": row.sub, "units": row.quantity,
            "speed": speed.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "week": math.ceil(speed * 7),
            "week_ahead": math.ceil(ahead * 7),
            "stock": on_hand, "incoming": coming, "days": days,
            "runs_out": today + datetime.timedelta(days=days) if state != "habis" and days is not None
                and days < 3650 else None,
            "order": max(0, need), "order_value": max(0, need) * (cost or ZERO), "no_cost": cost is None,
            "trend": trend, "state": state})
    order_rank = {"habis": 0, "segera": 1, "aman": 2, "berlebih": 3}
    rows.sort(key=lambda r: (order_rank[r["state"]], r["days"] if r["days"] is not None else 10 ** 6, -r["units"]))
    counts = Counter(r["state"] for r in rows)
    chosen = params.get("status") or ""
    shown = [r for r in rows if not chosen or r["state"] == chosen]
    return {"start": start, "end": today, "label": f"{base} hari terakhir", "base": base, "lead": lead,
        "cover": cover, "rows": shown, "all": len(rows), "chosen": chosen,
        "states": [{"code": c, "label": t, "count": counts.get(c, 0)} for c, t in RESTOCK_STATES],
        "to_order": sum(1 for r in rows if r["order"]), "order_value": sum((r["order_value"] for r in rows), ZERO),
        "weeks": _weekly_forecast(store, today, base, channel, season),
        "season": season, "use_season": use_season, "factor": factor,
        "season_possible": season is not None or (not use_season and seasonality(store, today, base, lead + cover,
            channel) is not None)}


def _weekly_forecast(store, today, base, channel, season=None):
    """The last 12 weeks of net sales (Monday weeks) and the next 4 at the average of the last ``base`` days, each
    times last year's ratio for that week when ``season`` is given."""
    monday = today - datetime.timedelta(days=today.weekday())
    first = monday - datetime.timedelta(weeks=11)
    totals = defaultdict(lambda: ZERO)
    for day, subtotal, discount in _invoices(store, first, today, channel).values_list("issued_on", "subtotal",
            "discount"):
        totals[day - datetime.timedelta(days=day.weekday())] += (subtotal or ZERO) - (discount or ZERO)
    recent = _invoices(store, today - datetime.timedelta(days=base - 1), today, channel).values_list("subtotal",
        "discount")
    per_week = sum(((s or ZERO) - (d or ZERO) for s, d in recent), ZERO) * 7 / base
    per_week = per_week.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    weeks = [{"start": first + datetime.timedelta(weeks=i), "value": totals[first + datetime.timedelta(weeks=i)],
        "forecast": False, "partial": first + datetime.timedelta(weeks=i) == monday} for i in range(12)]
    shape = season["weeks"] if season else [Decimal(1)] * 4
    weeks += [{"start": monday + datetime.timedelta(weeks=i), "forecast": True, "partial": False,
        "value": (per_week * shape[i - 1]).quantize(Decimal(1), rounding=ROUND_HALF_UP), "ratio": shape[i - 1]}
        for i in range(1, 5)]
    peak = max((w["value"] for w in weeks), default=ZERO) or 1
    for w in weeks:
        w["height"] = _pct(w["value"], peak) if w["value"] > 0 else 0.0
        w["label"] = f"{w['start'].day} {MONTHS[w['start'].month - 1]}"
    return {"weeks": weeks, "per_week": per_week, "next4": sum((w["value"] for w in weeks if w["forecast"]), ZERO),
        "peak": peak, "seasonal": bool(season)}


# ----------------------------------------------------------------------------------------------------------------
# Owner overview: one number from each page

def overview(store, params, today=None):
    from . import size_analysis
    today = today or timezone.localdate()
    params = {**{k: params.get(k) for k in ("range", "date_from", "date_to", "channel")}}
    prod = products(store, params, today)
    cust = customers(store, params, today)
    sizes = size_analysis.analyze(store, params, today)
    times = timing(store, params, today)
    stock = restock(store, {"channel": params.get("channel")}, today)
    pairs = baskets(store, params, today)
    states = {s["code"]: s["count"] for s in stock["states"]}
    segments = {s["code"]: s for s in cust["segments"]}
    invoices = _invoices(store, prod["start"], prod["end"], params.get("channel") or "").count()
    top_product = prod["rows"][0] if prod["rows"] else None
    chans = channel_profit(store, params, today)
    place = _top_province(store, prod["start"], prod["end"], params.get("channel") or "", today)
    return {"start": prod["start"], "end": prod["end"], "label": prod["label"], "net": prod["net"],
        "profit": prod["profit"], "margin": prod["margin"], "invoices": invoices,
        "basket": (prod["net"] / invoices).quantize(Decimal(1), rounding=ROUND_HALF_UP) if invoices else ZERO,
        "units": prod["units"], "change": sizes["change"] if sizes["measure"] == "unit" else None,
        "top_product": top_product, "a_items": prod["classes"][0]["items"], "a_share": prod["classes"][0]["share_net"],
        "dead_value": prod["dead_value"], "dead_count": prod["dead_count"],
        "top_size": sizes["top"] if sizes["dim"] == "ukuran" else None,
        "active": cust["active"], "new": cust["new"], "repeat_pct": cust["repeat_pct"],
        "risk": segments["berisiko"]["count"] + segments["tidur"]["count"], "champions": segments["juara"]["count"],
        "best_day": times["best_day"], "best_hour": times["best_hour"],
        "out": states.get("habis", 0), "soon": states.get("segera", 0), "to_order": stock["to_order"],
        "order_value": stock["order_value"], "next4": stock["weeks"]["next4"],
        "pair": pairs["rows"][0] if pairs["rows"] else None, "weeks": stock["weeks"],
        "best_channel": chans["best"] if chans["best"] and chans["best"]["kept"] > 0 else None,
        "losing_channels": sum(1 for r in chans["rows"] if r["after_ads"] < 0), "province": place}


def _top_province(store, start, end, channel, today):
    """Where most of the period's sales went (Analitik penjualan's provinces): name, its share of all the omzet, and
    how much of the omzet has no province."""
    from django.http import QueryDict

    from . import analytics
    params = QueryDict(mutable=True)
    params.update({"date_from": start.isoformat(), "date_to": end.isoformat()})
    if channel:
        params["channel"] = channel
    data = analytics.analyze(store, params, today)
    if not data["provinces"]:
        return None
    top = data["provinces"][0]
    return {"name": top["name"], "buyers": top["buyers"], "share": _pct(top["revenue"], data["revenue"]),
        "unknown": data["unknown_province"]["revenue"] if data["unknown_province"] else ZERO}


# ----------------------------------------------------------------------------------------------------------------
# Profit per channel after ads

def channel_profit(store, params, today=None):
    """Per channel, from Laba per pesanan (`order_profit`): sales → returns → HPP → marketplace cut → courier paid →
    profit → the channel's ads from the ledger → after ads; ROAS and the change against the span before."""
    from . import order_profit
    today = today or timezone.localdate()
    start, end, label = period(params, today)
    span = (end - start).days + 1
    now = order_profit.channels(store, start, end)
    before = order_profit.channels(store, start - datetime.timedelta(days=span), start - datetime.timedelta(days=1))
    earlier = {c.channel: c.after_ads for c in before["channels"]}
    peak = max((c.kept for c in now["channels"]), default=ZERO) or 1
    rows = []
    for c in now["channels"]:
        steps = [("Penjualan bersih", c.net_sales), ("Ongkir ditagih", c.shipping), ("Retur", -c.returns),
            ("HPP", -c.cogs), ("Potongan marketplace", -c.fees), ("Ongkir dibayar", -c.courier), ("Iklan", -c.ads)]
        rows.append({"code": c.channel, "label": c.label, "orders": c.orders, "kept": c.kept, "returns": c.returns,
            "cogs": c.cogs, "fees": c.fees, "courier": c.courier, "shipping": c.shipping, "profit": c.profit,
            "ads": c.ads, "after_ads": c.after_ads, "margin": float(c.after_ads_pct) if c.kept else None,
            "fee_pct": float(c.fee_pct) if c.kept else None,
            "roas": float(c.kept / c.ads) if c.ads else None, "losing": c.losing, "estimated": c.estimated,
            "missing_cost": c.missing_cost, "change": _delta(c.after_ads, earlier[c.channel])
                if earlier.get(c.channel) and earlier[c.channel] > 0 else None,
            "bar": _pct(c.kept, peak) if c.kept > 0 else 0.0,
            "kept_bar": _pct(max(c.after_ads, ZERO), c.kept) if c.kept > 0 else 0.0,
            "steps": steps})
    chosen = params.get("pilih") or ""
    total = now["total"]
    return {"start": start, "end": end, "label": label, "rows": rows, "chosen": chosen,
        "detail": next((r for r in rows if r["code"] == chosen), None),
        "total": {"orders": total.orders, "kept": total.kept, "profit": total.profit, "ads": total.ads,
            "after_ads": total.after_ads, "margin": float(total.after_ads_pct) if total.kept else None,
            "estimated": total.estimated, "missing_cost": total.missing_cost, "losing": total.losing},
        "general_ads": now["general_ads"], "after_all_ads": now["after_all_ads"],
        "best": max(rows, key=lambda r: r["after_ads"]) if rows else None,
        "worst": min(rows, key=lambda r: r["margin"] if r["margin"] is not None else 999) if rows else None}


def variant_dashboard(store, params, today=None):
    """Dasbor analisis (``channels/dashboard.py``): the one screen for the variants that sell."""
    from . import dashboard
    return dashboard.build(store, params, today or timezone.localdate())


PANEL_KEYS = ("range", "date_from", "date_to", "channel")
RESTOCK_SHOWN = 8


def dashboard_panels(store, params, today=None):
    """What the one Analisis page adds from the detail pages, under the period and channel only (the other
    filters are about items, not these): real profit per channel, customer segments, and what to restock."""
    today = today or timezone.localdate()
    base = {k: params.get(k) for k in PANEL_KEYS if params.get(k)}
    money = channel_profit(store, base, today)
    people = customers(store, base, today)
    stock = restock(store, {"channel": base.get("channel", "")}, today)
    segments = sorted((s for s in people["segments"] if s["count"]), key=lambda s: -s["value"])
    peak = max((s["count"] for s in segments), default=0) or 1
    for s in segments:
        s["bar"] = _pct(s["count"], peak)
    return {"channels": money, "segments": segments, "buyers": people,
        "restock": {"rows": [r for r in stock["rows"] if r["state"] in ("habis", "segera")][:RESTOCK_SHOWN],
            "states": stock["states"], "to_order": stock["to_order"], "order_value": stock["order_value"],
            "base": stock["base"], "lead": stock["lead"], "cover": stock["cover"], "weeks": stock["weeks"]}}
