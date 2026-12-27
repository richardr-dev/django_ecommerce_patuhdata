"""Rekonsiliasi per pesanan: did the marketplace pay every order, and pay it right?

One row per order of one shop, sold in the period (``basis="jual"``, by the marketplace's order time) or released in
it (``basis="cair"``). For each: what the buyer paid, returns credited, what the marketplace should have kept
(the shop's Kalkulator harga table on the goods value, plus the buyer's ongkir it passes to the courier and its PPh
22), what it released, and the gap. Ads taken out of a release are the seller's own spending, so they are added
back before comparing. Reads only; the estimate is a guide for a claim in Seller Center, never booked.

Statuses, worst first:
- ``batal``: money released for an order cancelled or returned in full (or whose invoice was voided);
- ``kurang``: released less than expected by more than the tolerance: the cut was higher than the table;
- ``telat``: sold ``late_days`` (``recon.limits``) or more days ago and nothing released yet;
- ``tarif``: released, but the company has no fee table of its own and the partner set none, so the cut cannot be
  checked: never called right or wrong from the built-in guess;
- ``belum``: not released yet, still within the usual wait;
- ``lebih``: released more than expected (a lower cut, a subsidy): fine, shown for completeness;
- ``cocok``: within the tolerance.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Max, Q
from django.utils import timezone

from . import later_settlements, settlement_lines
from .models import ChannelOrder, ChannelOrderIncome
from .recon import NOT_SALES, limits

ZERO = Decimal(0)
HUNDRED = Decimal(100)
STATUSES = {"batal": "Cair untuk pesanan batal", "kurang": "Potongan lebih besar", "telat": "Belum cair, lewat",
    "tarif": "Belum bisa dicek", "belum": "Belum cair", "lebih": "Cair lebih besar", "cocok": "Cocok"}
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
    checkable: bool = True        # False: no fee table to compare with
    breakdown: dict = field(default_factory=dict)
    lines: list = field(default_factory=list)     # each deduction under the report's own name
    remainder: Decimal = ZERO     # kept, but not itemised in the report
    later: list = field(default_factory=list)     # settlements after the normal release, inside ``released``
    pending: Decimal = ZERO       # returns or a cancellation the marketplace has not taken back yet (negative)

    @property
    def order(self):
        return self.channel_order.order

    @property
    def goods(self):
        return self.paid - self.shipping - self.returns

    @property
    def expected(self):
        """What should reach the seller: paid less returns, the cut and PPh 22. None without a fee table."""
        if self.cancelled:
            return ZERO
        if not self.checkable:
            return None
        return _money(self.paid - self.returns - self.expected_cut - self.expected_pph)

    @property
    def gap(self):
        """Released − expected: negative means the marketplace kept more than the table says."""
        return None if self.released is None or self.expected is None else _money(self.released - self.expected)

    @property
    def label(self):
        if self.status == "telat":
            return f"Belum cair, {self.days} hari"
        return STATUSES[self.status]


def _tolerance(row, limit):
    """Below this a gap is no claim: the fee table is an average and single orders vary."""
    return max(limit.min_gap, abs(row.goods) * limit.gap_pct / HUNDRED)


def _returns(order_ids):
    from apps.tax.models import CreditNote
    found = defaultdict(lambda: ZERO)
    for note in CreditNote.objects.filter(invoice__order_id__in=order_ids).exclude(
            status=CreditNote.STATUS_VOID).values("invoice__order_id", "total"):
        found[note["invoice__order_id"]] += note["total"] or ZERO
    return found


def _fee_pct(rates, order, fees, categories):
    """The cut (%) for one order: the table's, with the admin fee of each item's own category, weighed by value."""
    if not fees:
        return rates.fee_pct
    from .margin_guard import for_product
    lines = [(item.line_total or ZERO, item.product) for item in order.items.all()]
    total = sum((value for value, _ in lines), ZERO)
    if total <= 0:
        return rates.fee_pct
    return sum((value * (for_product(rates, product, fees, categories) if product else rates).fee_pct
        for value, product in lines), ZERO) / total


def build(channel, start, end, *, basis="jual", today=None):
    """``{"rows", "counts", "totals", "rates"}`` for one shop and period, worst status first, oldest first."""
    from .margin_guard import _store_categories, category_fees, rates_for
    today = today or timezone.localdate()
    basis = basis if basis in dict(BASES) else "jual"
    found = ChannelOrder.objects.filter(channel=channel).select_related("order", "order__invoice", "income").prefetch_related(
        "income__settlements__payout")
    if basis == "cair":
        found = found.filter(Q(income__released_on__range=(start, end)) |
            Q(income__settlements__released_on__range=(start, end))).distinct()
    else:
        found = found.filter(order__created_at__date__range=(start, end))
    rates, limit = rates_for(channel.store, channel.platform), limits(channel.store)
    fees = category_fees(channel.store, channel.platform)
    categories = _store_categories(channel.store) if fees else {}
    if fees:
        found = found.prefetch_related("order__items__product")
    found = list(found.filter(Q(income__isnull=False) | Q(order__invoice__isnull=False)).exclude(
        Q(income__isnull=True) & (Q(order__status__in=NOT_SALES) | Q(order__invoice__status="void"))))
    returns = _returns([co.order_id for co in found])
    pending = later_settlements.after_payout(channel.store, channel)
    rows = []
    for co in found:
        order = co.order
        invoice = getattr(order, "invoice", None)
        row = Row(channel_order=co, number=co.external_order_id, placed=timezone.localdate(order.created_at),
            paid=order.total, shipping=order.shipping_cost or ZERO, returns=returns[order.pk],
            checkable=rates.source != "default")
        row.cancelled = order.status in NOT_SALES or (invoice is not None and invoice.status == "void") or (
            row.returns >= row.paid > 0)
        goods = max(row.goods, ZERO)
        if goods > 0:
            row.expected_cut = _money(goods * _fee_pct(rates, order, fees, categories) / HUNDRED + rates.fixed_fee + row.shipping)
            row.expected_pph = _money(goods * rates.pph_pct / HUNDRED)
        income = co.income if hasattr(co, "income") else None
        if income is not None:
            row.ads, row.pph22, row.fees = income.ads, income.pph22, _money(income.fees_without_ads)
            row.released = _money(income.net_released + income.ads)
            row.released_on, row.reference = income.released_on, income.payout_reference
            row.breakdown = {name: getattr(income, name) for name in ChannelOrderIncome.FEE_FIELDS
                if getattr(income, name)}
            row.lines, row.remainder = settlement_lines.of(income)
            row.later, row.pending = list(income.settlements.all()), pending.get(order.pk, ZERO)
            row.days = (row.released_on - row.placed).days if row.released_on else 0
        if row.released is None:
            row.days = max((today - row.placed).days, 0)      # still waiting today, whatever month is shown
            row.status = "telat" if row.days >= limit.late_days else "belum"
        elif row.cancelled and row.released > limit.min_gap:
            row.status = "batal"
        elif not row.checkable and not row.cancelled:
            row.status = "tarif"
        elif row.gap < -_tolerance(row, limit):
            row.status = "kurang"
        elif row.gap > _tolerance(row, limit):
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
    return {"rows": rows, "counts": counts, "totals": totals, "rates": rates, "limits": limit, "basis": basis, "start": start,
        "end": end, "deductions": settlement_lines.summary([co.income for co in found if hasattr(co, "income")])}


def latest_month(channels, start, basis="jual"):
    """First day of the latest month before or after ``start``'s that has orders (sold or released), else None: an empty
    month offers it instead of a page of zeros."""
    orders = ChannelOrder.objects.filter(channel__in=channels)
    if basis == "cair":
        day = orders.aggregate(day=Max("income__released_on"))["day"]
    else:
        moment = orders.filter(Q(income__isnull=False) | Q(order__invoice__isnull=False)).aggregate(
            day=Max("order__created_at"))["day"]
        day = moment and timezone.localdate(moment)
    first = day and day.replace(day=1)
    return first if first and first != start else None


def search(rows, q="", status=""):
    q = (q or "").strip().lower()
    if status == "masalah":
        rows = [r for r in rows if r.status in ("batal", "kurang", "telat")]
    elif status in STATUSES:
        rows = [r for r in rows if r.status == status]
    if q:
        rows = [r for r in rows if q in r.number.lower() or q in (r.reference or "").lower()]
    return rows
