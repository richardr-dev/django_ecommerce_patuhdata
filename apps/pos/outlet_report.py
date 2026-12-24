"""Penjualan per outlet: every outlet's register sales side by side for one period. Reads only.

What a figure means:
- ``sold``: what buyers owed on paid receipts (``PosSale.total``: PPN included when the shelf price includes it, after
  discounts and rounding), on the day of the receipt. A voided receipt is not a sale; it is only counted (``voids``).
- ``returned``: credit notes on those outlets' receipts, on the day of the note, whenever the receipt was made.
- ``net`` = sold − returned. A swap (tukar) is both: the goods brought back are a credit note, the new goods a receipt, so
  an even swap adds nothing. Swaps are not counted in ``count``, nor their carried discount in ``discount``.
- ``methods``: how the receipts were paid; with "Barang ditukar" they add up to ``sold``.
- ``special``: receipts priced from a customer's price list (``cart[].price_list``), listed one by one, because a cashier
  who picks the wrong customer gives that customer's price away.
Outlets, cashiers and days are three groupings of the same receipts and notes, so each adds up to the same totals."""
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Count, Sum
from django.utils import timezone

from apps.accounting import reports
from apps.shops import sites
from apps.shops.models import Customer
from apps.tax.models import CreditNote

from .models import PosRegister, PosSale, PosShift, PosTender

ZERO = Decimal(0)
DAILY = 45                  # a longer period is shown per month
SPECIAL_SHOWN = 50


def _row(**extra):
    return {"count": 0, "swaps": 0, "sold": ZERO, "returned": ZERO, "discount": ZERO, "voids": 0, "voided": ZERO,
        "special": ZERO, "special_count": 0, "short": ZERO, "over": ZERO, **extra}


def _finish(row):
    row["net"] = row["sold"] - row["returned"]
    row["average"] = (row["sold_new"] / row["count"]).quantize(Decimal(1), rounding=ROUND_HALF_UP) if row["count"] else ZERO
    return row


def _person(first, last, username):
    return f"{first} {last}".strip() or username


def _discount(ticket, cart):
    return ticket + sum((Decimal(str(line.get("discount") or 0)) for line in cart or []), ZERO)


def _net_by_outlet(outlets, start, end):
    """Only the net per outlet, for the period before."""
    net = defaultdict(Decimal)
    for outlet, total in PosSale.objects.filter(register__outlet__in=outlets, status=PosSale.PAID,
            sold_at__date__range=(start, end)).order_by().values_list("register__outlet").annotate(Sum("total")):
        net[outlet] += total
    for outlet, total in _notes(outlets, start, end).order_by().values_list(
            "invoice__pos_sale__register__outlet").annotate(Sum("total")):
        net[outlet] -= total
    return net


def _notes(outlets, start, end):
    return CreditNote.objects.filter(invoice__pos_sale__register__outlet__in=outlets, issued_on__range=(start, end),
        status=CreditNote.STATUS_ISSUED)


def build(store, user, start, end):
    """The report for the outlets ``user`` may see (``sites``)."""
    registers = PosRegister.objects.filter(store=store, outlet__in=sites.warehouses(user, store))
    outlets = {pk: _row(pk=pk, name=name, sold_new=ZERO) for pk, name in
        registers.order_by("outlet__name").values_list("outlet", "outlet__name").distinct()}
    total, cashiers, buckets = _row(name="Semua outlet", sold_new=ZERO), {}, {}
    monthly = (end - start).days >= DAILY
    special = []

    def cashier(pk, name):
        return cashiers.setdefault(pk, _row(pk=pk, name=name, sold_new=ZERO, outlets=set()))

    def in_bucket(day, outlet, amount):
        key = day.replace(day=1) if monthly else day
        bucket = buckets.setdefault(key, defaultdict(Decimal))
        bucket[outlet] += amount

    sales = PosSale.objects.filter(register__outlet__in=outlets, sold_at__date__range=(start, end)).order_by(
        "-sold_at").values_list("pk", "number", "register__outlet", "cashier", "cashier__first_name",
        "cashier__last_name", "cashier__username", "customer", "status", "sold_at", "total", "discount", "cart",
        "exchanged_from")
    for (pk, number, outlet, who, first, last, username, customer, status, at, amount, ticket, cart,
            swapped) in sales.iterator():
        person = cashier(who, _person(first, last, username))
        person["outlets"].add(outlets[outlet]["name"])
        rows = (outlets[outlet], person, total)
        at_list = next((line["price_list"] for line in cart or [] if line.get("price_list")), None)
        for row in rows:
            if status == PosSale.VOID:
                row["voids"] += 1
                row["voided"] += amount
                continue
            row["sold"] += amount
            if swapped:
                row["swaps"] += 1
                continue
            row["count"] += 1
            row["sold_new"] += amount
            row["discount"] += _discount(ticket, cart)
            if at_list:
                row["special"] += amount
                row["special_count"] += 1
        if status == PosSale.VOID:
            continue
        in_bucket(timezone.localtime(at).date(), outlet, amount)
        if at_list and not swapped and len(special) < SPECIAL_SHOWN:
            special.append({"pk": pk, "number": number, "at": at, "outlet": outlets[outlet]["name"],
                "cashier": person["name"], "customer": customer, "list": at_list, "total": amount})

    for outlet, who, first, last, username, day, amount in _notes(outlets, start, end).values_list(
            "invoice__pos_sale__register__outlet", "invoice__pos_sale__cashier",
            "invoice__pos_sale__cashier__first_name", "invoice__pos_sale__cashier__last_name",
            "invoice__pos_sale__cashier__username", "issued_on", "total"):
        person = cashier(who, _person(first, last, username))
        person["outlets"].add(outlets[outlet]["name"])
        for row in (outlets[outlet], person, total):
            row["returned"] += amount
        in_bucket(day, outlet, -amount)

    for outlet, who, first, last, username, variance in PosShift.objects.filter(register__outlet__in=outlets,
            status=PosShift.CLOSED, closed_on__range=(start, end)).exclude(variance=0).values_list("register__outlet",
            "closed_by", "closed_by__first_name", "closed_by__last_name", "closed_by__username", "variance"):
        person = cashier(who, _person(first or "", last or "", username or "-"))
        person["outlets"].add(outlets[outlet]["name"])
        for row in (outlets[outlet], person, total):
            row["short" if variance < 0 else "over"] += abs(variance)

    before = reports.previous(start, end)
    earlier = _net_by_outlet(outlets, *before)
    for row in [*outlets.values(), *cashiers.values(), total]:
        _finish(row)
    for pk, row in outlets.items():
        row["before"] = earlier[pk]
        row["share"] = row["net"] * 100 / total["net"] if total["net"] > 0 and row["net"] > 0 else ZERO
    total["before"] = sum(earlier.values(), ZERO)
    for row in [*outlets.values(), total]:
        row["change"] = (row["net"] - row["before"]) * 100 / row["before"] if row["before"] > 0 else None

    ranked = sorted(outlets.values(), key=lambda row: (-row["net"], row["name"]))
    names = dict(Customer.objects.filter(store=store, pk__in={s["customer"] for s in special}).values_list("pk", "name"))
    from apps.catalog.models import PriceList
    lists = dict(PriceList.objects.filter(store=store, pk__in={s["list"] for s in special}).values_list("pk", "name"))
    for row in special:
        row["customer"], row["list"] = names.get(row["customer"], "-"), lists.get(row["list"], "-")
    return {"start": start, "end": end, "before": before, "outlets": ranked, "total": total,
        "cashiers": sorted(cashiers.values(), key=lambda row: (-row["net"], row["name"])),
        "methods": _methods(outlets, ranked, start, end), "special": special, "monthly": monthly,
        "buckets": [{"day": day, "cells": [cells[row["pk"]] for row in ranked], "net": sum(cells.values(), ZERO)}
            for day, cells in sorted(buckets.items(), reverse=True)]}


def _methods(outlets, ranked, start, end):
    """One row per way of paying, one column per outlet (in the order of ``ranked``)."""
    amounts, counts = defaultdict(lambda: defaultdict(Decimal)), defaultdict(int)
    for method, outlet, amount, count in PosTender.objects.filter(sale__register__outlet__in=outlets,
            sale__status=PosSale.PAID, sale__sold_at__date__range=(start, end)).order_by().values_list("method",
            "sale__register__outlet").annotate(Sum("amount"), Count("pk")):
        amounts[method][outlet] += amount
        counts[method] += count
    return [{"label": label, "count": counts[code], "cells": [amounts[code][row["pk"]] for row in ranked],
        "total": sum(amounts[code].values(), ZERO)} for code, label in PosTender.METHODS if code in amounts]
