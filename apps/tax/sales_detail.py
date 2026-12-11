"""Laporan penjualan rinci: sales, returns, HPP and gross profit per customer, item, salesperson or month.

Accurate's "Rincian penjualan per pelanggan / per barang / per penjual" and "Laba kotor penjualan". The figures:

* **Penjualan** = invoice lines before PPN, after the line discount and the invoice's own discount (spread over the
  lines by value), for invoices issued in the period. Shipping (4200) and register rounding (4950) are not sales of
  goods and are left out. Void invoices and saldo awal invoices (``order_type="opening"``) are left out.
* **Retur & potongan** = credit notes issued in the period, before PPN, on the date of the note.
* **HPP** = the cost booked with the sale (``OrderItem.unit_cost``, copied when the sale was booked) less the cost of
  goods a credit note put back on the shelf. Damaged returns stay in HPP, as in the books.
* **Laba kotor** = penjualan − retur − HPP. Marketplace fees are not in it (see Laporan semua channel).

Lines sold without a cost price are counted (``missing_cost``) and the page warns, never showing a margin silently.
"""
import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from apps.orders.models import OrderItem

from .models import CreditNote, CreditNoteItem, Invoice, InvoiceItem, InvoicePayment

ZERO = Decimal(0)
CENT = Decimal("0.01")
GROUPS = {"pelanggan": "Per pelanggan", "barang": "Per barang", "penjual": "Per penjual", "bulan": "Per bulan"}
NO_SALESPERSON = "Tanpa penjual"
MONTHS = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def _money(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class Row:
    key: object
    label: str
    sub: str = ""
    quantity: Decimal = ZERO
    invoices: set = field(default_factory=set)
    sales: Decimal = ZERO
    returns: Decimal = ZERO
    cogs: Decimal = ZERO
    missing_cost: int = 0
    link: str = ""
    salesperson: object = None

    @property
    def net(self):
        return self.sales - self.returns

    @property
    def profit(self):
        return self.net - self.cogs

    @property
    def margin(self):
        return (self.profit * 100 / self.net).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if self.net else None

    @property
    def invoice_count(self):
        return len(self.invoices)


def invoices(store, start, end, *, salesperson=None, channel=""):
    rows = Invoice.objects.filter(store=store, issued_on__gte=start, issued_on__lte=end).exclude(
        status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exclude(order__order_type="opening")
    if channel:
        rows = rows.filter(order__channel=channel)
    if salesperson == "-":
        rows = rows.filter(salesperson__isnull=True)
    elif salesperson:
        rows = rows.filter(salesperson_id=salesperson)
    return rows


def notes(store, start, end, *, salesperson=None, channel=""):
    rows = CreditNote.objects.filter(store=store, issued_on__gte=start, issued_on__lte=end).exclude(
        status=CreditNote.STATUS_VOID).exclude(invoice__order__order_type="opening")
    if channel:
        rows = rows.filter(invoice__order__channel=channel)
    if salesperson == "-":
        rows = rows.filter(invoice__salesperson__isnull=True)
    elif salesperson:
        rows = rows.filter(invoice__salesperson_id=salesperson)
    return rows


def _costs(order_ids):
    """``{(order, product, variant): (cost, base units, units without cost)}`` from the sale's own lines."""
    found = defaultdict(lambda: [ZERO, ZERO, ZERO])
    for item in OrderItem.objects.filter(order_id__in=order_ids).values("order_id", "product_id", "variant_id",
            "quantity", "unit_cost"):
        slot = found[(item["order_id"], item["product_id"], item["variant_id"])]
        slot[1] += item["quantity"]
        if item["unit_cost"] is None:
            slot[2] += item["quantity"]
        else:
            slot[0] += item["unit_cost"] * item["quantity"]
    return found


def _line_key(group, invoice, item=None, month=None):
    if group == "pelanggan":
        customer = invoice.order.customer
        return (("c", customer.pk) if customer else ("n", invoice.buyer_name.strip().lower()),
            customer.name if customer else invoice.buyer_name, customer.company_name if customer else "",
            f"/books/customers/{customer.pk}/" if customer else "")
    if group == "penjual":
        person = invoice.salesperson
        return (person.pk if person else None, person.name if person else NO_SALESPERSON,
            f"komisi {person.commission_rate:g}%" if person and person.commission_rate else "", "")
    if group == "bulan":
        return (month, f"{MONTHS[month.month - 1]} {month.year}", "", "")
    if item.variant_id:
        return (("v", item.variant_id), (f"{item.product.name if item.product else item.description} · "
            f"{item.variant.name}"), item.variant.sku or item.sku, "")
    if item.product_id:
        return (("p", item.product_id), item.product.name, item.product.sku or item.sku, "")
    return (("s", item.description.strip().lower()), item.description, "jasa / lain-lain", "")


def build(store, start, end, *, group="pelanggan", salesperson=None, channel=""):
    """The report for ``start``..``end``: ``{"rows", "totals", "missing_cost", ...}``, rows biggest net sales first."""
    group = group if group in GROUPS else "pelanggan"
    rows = {}

    def row_for(key, label, sub, link):
        if key not in rows:
            rows[key] = Row(key=key, label=label, sub=sub, link=link)
        return rows[key]

    sold = list(invoices(store, start, end, salesperson=salesperson, channel=channel).select_related("order__customer",
        "salesperson"))
    costs = _costs([invoice.order_id for invoice in sold])
    items = defaultdict(list)
    for item in InvoiceItem.objects.filter(invoice__in=sold).select_related("product", "variant"):
        items[item.invoice_id].append(item)
    for invoice in sold:
        lines = items.get(invoice.pk, [])
        value = sum((line.line_total for line in lines), ZERO)
        share = (value - invoice.discount) / value if value else ZERO     # the invoice discount, spread by value
        units = defaultdict(Decimal)                                       # base units per goods key on this invoice
        for line in lines:
            if line.product_id:
                units[(line.product_id, line.variant_id)] += line.quantity * (line.unit_factor or 1)
        for line in lines:
            key, label, sub, link = _line_key(group, invoice, line, invoice.issued_on.replace(day=1))
            row = row_for(key, label, sub, link)
            row.invoices.add(invoice.pk)
            row.sales += line.line_total * share
            if group == "barang":
                row.quantity += line.quantity * (line.unit_factor or 1)
            if not line.product_id:
                continue
            cost, base, uncosted = costs.get((invoice.order_id, line.product_id, line.variant_id), (ZERO, ZERO, ZERO))
            mine = line.quantity * (line.unit_factor or 1)
            total_units = units[(line.product_id, line.variant_id)]
            if base and total_units:
                row.cogs += cost * mine / total_units
                if uncosted:
                    row.missing_cost += 1
            elif not invoice.from_deliveries:
                row.missing_cost += 1

    credited = list(notes(store, start, end, salesperson=salesperson, channel=channel).select_related("invoice__order__customer",
        "invoice__salesperson"))
    note_items = defaultdict(list)
    for item in CreditNoteItem.objects.filter(note__in=credited).select_related("product", "variant"):
        note_items[item.note_id].append(item)
    for note in credited:
        invoice, lines = note.invoice, note_items.get(note.pk, [])
        restocked = sum((line.restocked_cost * line.quantity * (line.unit_factor or 1) for line in lines
            if line.restock), ZERO)
        if group == "barang" and lines:
            for line in lines:
                key, label, sub, link = _line_key(group, invoice, line)
                row = row_for(key, label, sub, link)
                row.returns += line.line_total
                row.quantity -= line.quantity * (line.unit_factor or 1)
                if line.restock:
                    row.cogs -= line.restocked_cost * line.quantity * (line.unit_factor or 1)
            continue
        key, label, sub, link = _line_key(group, invoice, lines[0] if lines else None, note.issued_on.replace(day=1))
        row = row_for(key, label, sub, link)
        row.returns += note.subtotal
        row.cogs -= restocked

    table = sorted(rows.values(), key=lambda r: (-r.net, r.label))
    for row in table:
        row.sales, row.returns, row.cogs = _money(row.sales), _money(row.returns), _money(row.cogs)
    if group == "bulan":
        table.sort(key=lambda r: r.key)
    totals = Row(key="total", label="Jumlah")
    for row in table:
        totals.sales += row.sales
        totals.returns += row.returns
        totals.cogs += row.cogs
        totals.quantity += row.quantity
        totals.missing_cost += row.missing_cost
        totals.invoices |= row.invoices
    if group == "penjual":
        from .models import Salesperson
        people = {p.pk: p for p in Salesperson.objects.filter(store=store)}
        for row in table:
            row.salesperson = people.get(row.key)
    return {"group": group, "groups": GROUPS, "start": start, "end": end, "rows": table, "totals": totals,
        "missing_cost": totals.missing_cost}


def collected(store, start, end, *, salesperson=None):
    """Money received in the period on each salesperson's invoices, and the part of it that is DPP (the share of
    the invoice's total before PPN and shipping). ``{salesperson id or None: (received, dpp)}``. Write-offs are not
    money and are left out."""
    rows = InvoicePayment.objects.filter(invoice__store=store, paid_on__gte=start, paid_on__lte=end).exclude(
        method=InvoicePayment.METHOD_WRITEOFF).exclude(invoice__status=Invoice.STATUS_VOID).exclude(
        invoice__order__order_type="opening").select_related("invoice")
    if salesperson == "-":
        rows = rows.filter(invoice__salesperson__isnull=True)
    elif salesperson:
        rows = rows.filter(invoice__salesperson_id=salesperson)
    found = defaultdict(lambda: [ZERO, ZERO])
    for payment in rows:
        invoice = payment.invoice
        base = max(invoice.subtotal - invoice.discount, ZERO)
        found[invoice.salesperson_id][0] += payment.amount
        found[invoice.salesperson_id][1] += payment.amount * base / invoice.total if invoice.total else ZERO
    return {key: (_money(a), _money(b)) for key, (a, b) in found.items()}


def default_period(today=None):
    today = today or datetime.date.today()
    return today.replace(day=1), today
