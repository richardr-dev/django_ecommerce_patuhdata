"""Laba per pesanan: what each sale left the company, on one basis for every channel.

One row per invoice issued in the period (void and opening invoices out), the way the books see a sale:

    penjualan bersih   lines before PPN less the invoice discount
  + ongkir ditagih     shipping charged to the buyer (4200)
  − retur              credit notes on the invoice (before PPN), whenever issued
  − HPP                the cost the sale booked (``OrderItem.unit_cost``) less what returns put back on the shelf
  − biaya marketplace  the marketplace's own figures: its income report (``ChannelOrderIncome``, ads left out:
                       ads are counted per channel from the ledger), else what a sales sheet recorded
                       (``MarketplaceSaleCost`` fee + ongkir); a marketplace sale with neither is estimated from the
                       Kalkulator harga table (``margin_guard.rates_for``) and marked ``estimated``
  − ongkir dibayar     the courier Expense a sales sheet booked for the invoice ("Ongkir <number> · …", 6700)
  = laba

``channels`` adds the rows up per channel (the same figures, so a channel's profit is the sum of its orders) and
takes the channel's ads from the ledger (``reporting.ad_spend``) for "laba setelah iklan". A sale whose income report
and sales sheet both took a cost is ``double`` (the marketplace's cut is in the books twice).
"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from apps.orders.models import Order, OrderItem

ZERO = Decimal(0)
MARKETPLACES = ("shopee", "tokopedia", "tiktok_shop", "lazada")
THIN_PCT = Decimal(5)          # below this margin a sale is "tipis"
SHIPPING_COST_CATEGORY = "6700"
STATUSES = {"rugi": "Rugi", "tipis": "Tipis", "untung": "Untung"}


def _pct(part, whole):
    return (part * 100 / whole).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if whole else ZERO


def _money(value):
    return Decimal(value or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class OrderProfit:
    invoice: object
    channel: str
    label: str
    net_sales: Decimal = ZERO
    shipping: Decimal = ZERO
    returns: Decimal = ZERO
    cogs: Decimal = ZERO
    fees: Decimal = ZERO
    courier: Decimal = ZERO
    estimated: bool = False       # the marketplace's cut is estimated (no income report or sheet figure yet)
    double: bool = False          # both an income report and a sales sheet took the cut
    missing_cost: bool = False    # an item sold without a cost price: HPP is too low

    @property
    def sold(self):
        """Penjualan bersih plus ongkir ditagih: what the sale brought in before returns and costs."""
        return self.net_sales + self.shipping

    @property
    def kept(self):
        """Sales after returns, the base of the margin."""
        return self.net_sales - self.returns

    @property
    def revenue(self):
        return self.net_sales + self.shipping - self.returns

    @property
    def profit(self):
        return self.revenue - self.cogs - self.fees - self.courier

    @property
    def margin_pct(self):
        return _pct(self.profit, self.net_sales - self.returns)

    @property
    def status(self):
        if self.profit < 0:
            return "rugi"
        return "tipis" if self.margin_pct < THIN_PCT else "untung"


@dataclass
class ChannelProfit:
    channel: str
    label: str
    orders: int = 0
    net_sales: Decimal = ZERO
    shipping: Decimal = ZERO
    returns: Decimal = ZERO
    cogs: Decimal = ZERO
    fees: Decimal = ZERO
    courier: Decimal = ZERO
    profit: Decimal = ZERO
    ads: Decimal = ZERO
    losing: int = 0
    estimated: int = 0
    missing_cost: int = 0
    double: int = 0

    def add(self, row):
        self.orders += 1
        for name in ("net_sales", "shipping", "returns", "cogs", "fees", "courier"):
            setattr(self, name, getattr(self, name) + getattr(row, name))
        self.profit += row.profit
        self.losing += row.status == "rugi"
        self.estimated += row.estimated
        self.missing_cost += row.missing_cost
        self.double += row.double

    @property
    def sold(self):
        """Penjualan bersih plus ongkir ditagih: what the sale brought in before returns and costs."""
        return self.net_sales + self.shipping

    @property
    def kept(self):
        """Sales after returns, the base of the margin."""
        return self.net_sales - self.returns

    @property
    def margin_pct(self):
        return _pct(self.profit, self.net_sales - self.returns)

    @property
    def after_ads(self):
        return self.profit - self.ads

    @property
    def after_ads_pct(self):
        return _pct(self.after_ads, self.net_sales - self.returns)

    @property
    def fee_pct(self):
        return _pct(self.fees, self.net_sales - self.returns)


def _invoices(store, start, end, channel=""):
    from apps.tax.models import Invoice
    rows = Invoice.objects.filter(store=store, issued_on__gte=start, issued_on__lte=end).exclude(
        status=Invoice.STATUS_VOID).exclude(order__order_type="opening")
    if channel:
        rows = rows.filter(order__channel=channel)
    return rows.select_related("order", "order__customer", "order__consignment_partner")


def _estimate(store):
    from .margin_guard import rates_for
    tables = {}

    def cut(platform, value):
        if platform not in tables:
            tables[platform] = rates_for(store, platform)
        rates = tables[platform]
        return _money(value * rates.fee_pct / 100 + rates.fixed_fee)
    return cut


def orders(store, start, end, *, channel=""):
    """One ``OrderProfit`` per invoice issued from ``start`` to ``end``, in invoice order."""
    from apps.accounting.models import Expense
    from apps.tax.models import CreditNote, CreditNoteItem, InvoiceItem, MarketplaceSaleCost

    from .models import ChannelOrderIncome

    invoices = list(_invoices(store, start, end, channel).order_by("issued_on", "id"))
    ids = [invoice.pk for invoice in invoices]
    order_ids = [invoice.order_id for invoice in invoices]
    labels = dict(Order.CHANNELS)

    lines = defaultdict(lambda: ZERO)
    for item in InvoiceItem.objects.filter(invoice_id__in=ids).values("invoice_id", "line_total"):
        lines[item["invoice_id"]] += item["line_total"]
    costs, uncosted = defaultdict(lambda: ZERO), set()
    for item in OrderItem.objects.filter(order_id__in=order_ids).values("order_id", "quantity", "unit_cost",
            "product_id"):
        if item["unit_cost"] is None:
            if item["product_id"]:
                uncosted.add(item["order_id"])
            continue
        costs[item["order_id"]] += item["unit_cost"] * item["quantity"]

    returns, restocked = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    notes = CreditNote.objects.filter(invoice_id__in=ids).exclude(status=CreditNote.STATUS_VOID)
    for note in notes.only("id", "invoice_id", "subtotal"):
        returns[note.invoice_id] += note.subtotal
    for item in CreditNoteItem.objects.filter(note__in=notes, restock=True).values("note__invoice_id",
            "restocked_cost", "quantity", "unit_factor"):
        restocked[item["note__invoice_id"]] += (item["restocked_cost"] or ZERO) * item["quantity"] * (
            item["unit_factor"] or 1)

    fee_fields = ChannelOrderIncome.FEES_WITHOUT_ADS
    income = {}
    for row in ChannelOrderIncome.objects.filter(channel_order__order_id__in=order_ids).values(
            "channel_order__order_id", *fee_fields):
        income[row["channel_order__order_id"]] = sum((row[name] or ZERO for name in fee_fields), ZERO)
    sheet = {cost.invoice_id: cost.total for cost in MarketplaceSaleCost.objects.filter(invoice_id__in=ids)}
    numbers = {invoice.number: invoice.pk for invoice in invoices}
    courier = defaultdict(lambda: ZERO)
    if numbers:
        for expense in Expense.objects.filter(store=store, category=SHIPPING_COST_CATEGORY,
                description__startswith="Ongkir ").filter(
                date__gte=start, date__lte=end).only("description", "amount"):
            number = expense.description[len("Ongkir "):].split(" · ")[0]
            if number in numbers:
                courier[numbers[number]] += expense.amount

    estimate = _estimate(store)
    out = []
    for invoice in invoices:
        order = invoice.order
        row = OrderProfit(invoice=invoice, channel=order.channel, label=labels.get(order.channel, order.channel))
        row.net_sales = _money(lines[invoice.pk] - invoice.discount)
        row.shipping = invoice.shipping
        row.returns = returns[invoice.pk]
        row.cogs = _money(costs[order.pk] - restocked[invoice.pk])
        row.missing_cost = order.pk in uncosted
        row.courier = courier[invoice.pk]
        if order.pk in income:
            row.fees = income[order.pk]
            row.double = invoice.pk in sheet
        elif invoice.pk in sheet:
            row.fees = sheet[invoice.pk]
        elif order.channel in MARKETPLACES and order.consignment_partner_id is None and row.net_sales > 0:
            row.fees = estimate(order.channel, row.net_sales - row.returns)
            row.estimated = True
        out.append(row)
    return out


def channels(store, start, end, rows=None):
    """Per channel: the orders' figures added up, the channel's ads from the ledger, worst margin first."""
    from .reporting import ad_spend

    rows = orders(store, start, end) if rows is None else rows
    found = {}
    for row in rows:
        if row.channel not in found:
            found[row.channel] = ChannelProfit(row.channel, row.label)
        found[row.channel].add(row)
    ads, general = ad_spend(store, start, end)
    labels = dict(Order.CHANNELS)
    for code, amount in ads.items():
        if code not in found:
            found[code] = ChannelProfit(code, labels.get(code, code))
        found[code].ads += amount
    table = sorted(found.values(), key=lambda c: (c.after_ads_pct if c.net_sales else Decimal(-999), -c.net_sales))
    total = ChannelProfit("", "Jumlah")
    for c in table:
        for name in ("orders", "net_sales", "shipping", "returns", "cogs", "fees", "courier", "profit", "ads",
                "losing", "estimated", "missing_cost", "double"):
            setattr(total, name, getattr(total, name) + getattr(c, name))
    return {"channels": table, "total": total, "general_ads": general,
        "after_all_ads": total.after_ads - general}


def search(rows, q="", status=""):
    q = (q or "").strip().lower()
    if status in STATUSES:
        rows = [r for r in rows if r.status == status]
    if q:
        def hit(r):
            invoice, order = r.invoice, r.invoice.order
            return any(q in (text or "").lower() for text in (invoice.number, invoice.buyer_name,
                order.external_order_id))
        rows = [r for r in rows if hit(r)]
    return rows



def unbooked_cut(store, start, end):
    """The marketplace's cut on sales issued ``start``..``end`` that the books did not hold by ``end``: no sales-sheet
    cost (booked with the sale) and no income report released by then. Estimated from the Kalkulator harga table on
    the sale after the returns credited by ``end``. Returns ``(amount, sales)``; the month-end accrual books it."""
    from django.db.models import Sum

    from apps.tax.models import CreditNote, Invoice, InvoiceItem

    found = (_invoices(store, start, end).filter(order__channel__in=MARKETPLACES, order__consignment_partner__isnull=True)
        .filter(marketplace_cost__isnull=True)
        .exclude(order__channel_order__income__released_on__lte=end))
    ids = list(found.values_list("pk", flat=True))
    if not ids:
        return ZERO, 0
    lines = dict(InvoiceItem.objects.filter(invoice_id__in=ids).values("invoice_id").annotate(t=Sum("line_total"))
        .values_list("invoice_id", "t"))
    credited = dict(CreditNote.objects.filter(invoice_id__in=ids, issued_on__lte=end).exclude(
        status=CreditNote.STATUS_VOID).values("invoice_id").annotate(t=Sum("subtotal")).values_list("invoice_id", "t"))
    estimate, total, count = _estimate(store), ZERO, 0
    for invoice in Invoice.objects.filter(pk__in=ids).select_related("order").only("pk", "discount", "order__channel"):
        base = (lines.get(invoice.pk) or ZERO) - invoice.discount - (credited.get(invoice.pk) or ZERO)
        if base > 0:
            total += estimate(invoice.order.channel, base)
            count += 1
    return _money(total), count
