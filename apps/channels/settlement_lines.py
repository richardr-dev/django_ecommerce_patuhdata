"""What a marketplace deducted from one order, line by line, under the names its own report uses.

``ChannelOrderIncome.lines`` keeps them beside the fee fields the books use: ``[{"name", "kind", "amount"}]``, a positive
amount is a deduction, a negative one money given back. ``kind`` is the fee field it was booked to, ``pph22``,
``shipping_credit`` (lowers the shipping cost) or ``unknown`` (a money column nobody mapped: booked in ``other_fee``,
shown under its own name). ``None`` = settled before lines were kept: the fee fields are shown instead.

Lines + remainder = everything kept from the order (fees + PPh 22), always. The remainder is what the report did not
itemise; it is shown, never hidden. Reads only, except ``pack`` which prepares the value to store."""
from collections import namedtuple
from decimal import Decimal

from .models import ChannelOrderIncome

ZERO = Decimal(0)
UNKNOWN, CREDIT, TAX = "unknown", "shipping_credit", "pph22"
KINDS = {"commission": "Komisi", "service_fee": "Biaya layanan", "admin_fee": "Biaya admin & proses",
    "shipping_fee": "Ongkir", "voucher": "Voucher & diskon", "affiliate": "Afiliasi", "ads": "Iklan",
    "other_fee": "Biaya lain", TAX: "PPh 22", CREDIT: "Pengurang ongkir", UNKNOWN: "Belum dikenal"}
NOT_ITEMISED = "Tidak dirinci di laporan"
BUYER_SHIPPING = "Ongkir dari pembeli yang sudah masuk nilai pesanan"

Line = namedtuple("Line", "name kind amount")


def merged(lines):
    """The same name and kind added up, in the order first seen."""
    found = {}
    for name, kind, amount in lines:
        found[(name, kind)] = found.get((name, kind), ZERO) + amount
    return [Line(name, kind, amount) for (name, kind), amount in found.items() if amount]


def buyer_paid_shipping(row, shipping, unexplained):
    """How much of what the report leaves ``unexplained`` is shipping the buyer paid. The order's total includes that
    shipping (``shipping``, ongkir on the invoice), while the report already took it off the courier's charge, or did not
    name it at all: then only the exact amount counts. Never more than the report, the order or the gap says."""
    if shipping <= 0 or unexplained <= 0:
        return ZERO
    if abs(unexplained - shipping) <= 1:
        return unexplained
    credited = sum((-line.amount for line in merged(row.lines) if line.kind == CREDIT
        and "dibayar pembeli" in line.name.lower()), ZERO)
    return max(min(credited, shipping, unexplained), ZERO)


def buyer_shipping_in(lines):
    """The buyer-paid shipping inside an order's stored ``lines``: a cost of the order, but not the marketplace's fee."""
    return sum((Decimal(line["amount"]) for line in lines or [] if line["name"] == BUYER_SHIPPING), ZERO)


def pack(lines):
    return [{"name": line.name, "kind": line.kind, "amount": str(line.amount)} for line in merged(lines)]


def of(income):
    """``(lines, remainder)`` of one settled order."""
    if income.lines is None:
        named = [Line(KINDS[name], name, getattr(income, name)) for name in ChannelOrderIncome.FEE_FIELDS]
        return [line for line in [*named, Line(KINDS[TAX], TAX, income.pph22)] if line.amount], ZERO
    lines = [Line(line["name"], line["kind"], Decimal(line["amount"])) for line in income.lines]
    return lines, income.total_fees + income.pph22 - sum((line.amount for line in lines), ZERO)


def summary(incomes):
    """The deductions of many orders by name: ``{"rows": [{name, kind, label, orders, total}], "remainder",
    "remainder_orders", "total", "unknown"}``; rows + remainder = total. Biggest first, unknown names on top."""
    found, remainder, remainder_orders, total = {}, ZERO, 0, ZERO
    for income in incomes:
        lines, rest = of(income)
        total += income.total_fees + income.pph22
        remainder += rest
        remainder_orders += bool(rest)
        for line in lines:
            row = found.setdefault((line.name, line.kind), {"name": line.name, "kind": line.kind,
                "label": KINDS.get(line.kind, line.kind), "orders": 0, "total": ZERO})
            row["orders"] += 1
            row["total"] += line.amount
    rows = sorted(found.values(), key=lambda r: (r["kind"] != UNKNOWN, -abs(r["total"]), r["name"]))
    return {"rows": rows, "remainder": remainder, "remainder_orders": remainder_orders, "total": total,
        "unknown": [row for row in rows if row["kind"] == UNKNOWN]}
