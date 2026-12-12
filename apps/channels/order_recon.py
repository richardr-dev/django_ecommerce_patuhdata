"""Rekonsiliasi per pesanan: did the marketplace pay every order, and pay it right?

One row per order of one shop, sold in the period (``basis="jual"``, by the marketplace's order time) or released in
it (``basis="cair"``). For each: what the buyer paid, returns credited, what the marketplace should have kept
(the shop's Kalkulator harga table on the goods value, plus the buyer's ongkir it passes to the courier and its PPh
22), what it released, and the gap. Ads taken out of a release are the seller's own spending, so they are added
back before comparing. Reads only; the estimate is a guide for a claim in Seller Center, never booked.

Statuses, worst first:
- ``batal``: money released for an order cancelled or returned in full (or whose invoice was voided);
- ``kurang``: released less than expected by more than the tolerance: the cut was higher than the table;
- ``telat``: sold ``recon.LATE_DAYS`` or more days ago and nothing released yet;
- ``belum``: not released yet, still within the usual wait;
- ``lebih``: released more than expected (a lower cut, a subsidy): fine, shown for completeness;
- ``cocok``: within the tolerance.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Q
from django.utils import timezone

from .models import ChannelOrder, ChannelOrderIncome
from .recon import LATE_DAYS, NOT_SALES

ZERO = Decimal(0)
HUNDRED = Decimal(100)
TOLERANCE_MIN = Decimal(1000)      # rupiah: rounding, a Rp500 voucher… never a claim
TOLERANCE_PCT = Decimal(3)         # % of the goods value: the table is an average, single orders vary
STATUSES = {"batal": "Cair untuk pesanan batal", "kurang": "Potongan lebih besar", "telat": "Belum cair, lewat",
    "belum": "Belum cair", "lebih": "Cair lebih besar", "cocok": "Cocok"}
ORDER = list(STATUSES)
BASES = (("jual", "Terjual di periode"), ("cair", "Dana cair di periode"))


def _money(value):
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class Row:
    channel_order: ChannelOrder
    number: str
    placed: date
    paid: Decimal                 # what the buyer paid (order total, buyer's ongkir included)
    shipping: Decimal             # the buyer's ongkir in it
    returns: Decimal = ZERO       # credit notes on the invoice (with PPN)
    expected_cut: Decimal = ZERO
    expected_pph: Decimal = ZERO
    released: Decimal | None = None   # net released + ads taken out of it; None = not released
    fees: Decimal = ZERO          # the marketplace's own cut (fees without ads)
    ads: Decimal = ZERO
    pph22: Decimal = ZERO
    released_on: date | None = None
    reference: str = ""
    days: int = 0
    status: str = "cocok"
    cancelled: bool = False
    breakdown: dict = field(default_factory=dict)

    @property
    def order(self):
        return self.channel_order.order

    @property
    def goods(self):
        return self.paid - self.shipping - self.returns

    @property
    def expected(self):
        """What should reach the seller: paid less returns, the cut and PPh 22."""
        if self.cancelled:
            return ZERO
        return _money(self.paid - self.returns - self.expected_cut - self.expected_pph)

    @property
    def gap(self):
        """Released − expected: negative means the marketplace kept more than the table says."""
        return None if self.released is None else _money(self.released - self.expected)

    @property
    def label(self):
        if self.status == "telat":
            return f"Belum cair, {self.days} hari"
        return STATUSES[self.status]


def _tolerance(row):
    return max(TOLERANCE_MIN, abs(row.goods) * TOLERANCE_PCT / HUNDRED)


def _returns(order_ids):
    from apps.tax.models import CreditNote
    found = defaultdict(lambda: ZERO)
    for note in CreditNote.objects.filter(invoice__order_id__in=order_ids).exclude(
            status=CreditNote.STATUS_VOID).values("invoice__order_id", "total"):
        found[note["invoice__order_id"]] += note["total"] or ZERO
    return found


def build(channel, start, end, *, basis="jual", today=None):
    """``{"rows", "counts", "totals", "rates"}`` for one shop and period, worst status first, oldest first."""
    from .margin_guard import rates_for
    today = today or timezone.localdate()
    basis = basis if basis in dict(BASES) else "jual"
    found = ChannelOrder.objects.filter(channel=channel).select_related("order", "order__invoice", "income")
    if basis == "cair":
        found = found.filter(income__released_on__range=(start, end))
    else:
        found = found.filter(order__created_at__date__range=(start, end))
    found = list(found.filter(Q(income__isnull=False) | Q(order__invoice__isnull=False)).exclude(
        Q(income__isnull=True) & (Q(order__status__in=NOT_SALES) | Q(order__invoice__status="void"))))
    rates = rates_for(channel.store, channel.platform)
    returns = _returns([co.order_id for co in found])
    rows = []
    for co in found:
        order = co.order
        invoice = getattr(order, "invoice", None)
        row = Row(channel_order=co, number=co.external_order_id, placed=timezone.localdate(order.created_at),
            paid=order.total, shipping=order.shipping_cost or ZERO, returns=returns[order.pk])
        row.cancelled = order.status in NOT_SALES or (invoice is not None and invoice.status == "void") or (
            row.returns >= row.paid > 0)
        goods = max(row.goods, ZERO)
        if goods > 0:
            row.expected_cut = _money(goods * rates.fee_pct / HUNDRED + rates.fixed_fee + row.shipping)
            row.expected_pph = _money(goods * rates.pph_pct / HUNDRED)
        income = co.income if hasattr(co, "income") else None
        if income is not None:
            row.ads, row.pph22, row.fees = income.ads, income.pph22, _money(income.fees_without_ads)
            row.released = _money(income.net_released + income.ads)
            row.released_on, row.reference = income.released_on, income.payout_reference
            row.breakdown = {name: getattr(income, name) for name in ChannelOrderIncome.FEE_FIELDS
                if getattr(income, name)}
            row.days = (row.released_on - row.placed).days if row.released_on else 0
        if row.released is None:
            row.days = max((min(today, end) - row.placed).days, 0)
            row.status = "telat" if row.days >= LATE_DAYS else "belum"
        elif row.cancelled and row.released > TOLERANCE_MIN:
            row.status = "batal"
        elif row.gap < -_tolerance(row):
            row.status = "kurang"
        elif row.gap > _tolerance(row):
            row.status = "lebih"
        rows.append(row)
    rows.sort(key=lambda r: (ORDER.index(r.status), r.placed, r.number))
    counts = {key: sum(1 for r in rows if r.status == key) for key in STATUSES}
    totals = {
        "orders": len(rows), "paid": sum((r.paid for r in rows), ZERO),
        "released": sum((r.released for r in rows if r.released is not None), ZERO),
        "unreleased": sum((r.paid - r.returns for r in rows if r.released is None and not r.cancelled), ZERO),
        "short": -sum((r.gap for r in rows if r.status == "kurang"), ZERO),
        "on_cancelled": sum((r.released for r in rows if r.status == "batal"), ZERO),
        "late": sum((r.paid - r.returns for r in rows if r.status == "telat"), ZERO),
    }
    return {"rows": rows, "counts": counts, "totals": totals, "rates": rates, "basis": basis, "start": start,
        "end": end}


def search(rows, q="", status=""):
    q = (q or "").strip().lower()
    if status == "masalah":
        rows = [r for r in rows if r.status in ("batal", "kurang", "telat")]
    elif status in STATUSES:
        rows = [r for r in rows if r.status == status]
    if q:
        rows = [r for r in rows if q in r.number.lower() or q in (r.reference or "").lower()]
    return rows
