"""Laporan tagihan mitra: everything a mitra (reseller) owes, and one payment that settles many of its documents.

A mitra owes through two kinds of document:
- **invoices** sold to it on the invoice form ("Jual ke mitra") or by the sales sheet import (the order carries
  ``consignment_partner``), which may each name a different end buyer;
- **settlements** of consignment sell-through, from "Sudah ditagih" on.

The statement (``statement``) lists both with their payments, credit notes and write-offs and a running balance;
its closing balance equals what ``open_items`` still owes (pinned by the tests).

One transfer from a mitra usually pays many documents at once. ``receive`` spreads it: the invoice part becomes
one ordinary ``CustomerReceipt`` (number RC/…, payer = the mitra's name) whose allocations are invoice payments,
so voiding that receipt reopens those invoices as usual; each settlement part is a ``SettlementPayment`` carrying
the same reference and linked to that receipt (``SettlementPayment.receipt``), so voiding the receipt voids those too.
All in one transaction, or nothing. A payment above what is open is refused (no credit is
left with a mitra: record the rest as uang muka on Terima pembayaran if it is really meant)."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.tax.customer_statement import build, invoice_events
from apps.tax.models import Invoice, InvoicePayment
from apps.tax.receipts import OPEN, ReceiptError, receive_payment

from .models import Settlement
from .services import SettlementError, record_payment

ZERO = Decimal(0)
SETTLEMENT = "Settlement"      # one settlement may cover sales of several marketplaces
BILLED = [Settlement.STATUS_INVOICED, Settlement.STATUS_PARTIAL, Settlement.STATUS_PAID, Settlement.STATUS_CLOSED]
SETTLEMENT_OPEN = [Settlement.STATUS_INVOICED, Settlement.STATUS_PARTIAL]
# An invoice payment method → the closest settlement payment method.
SETTLEMENT_METHOD = {InvoicePayment.METHOD_CASH: "cash", InvoicePayment.METHOD_TRANSFER: "bank_transfer"}


class PartnerPaymentError(ValueError):
    pass


@dataclass
class OpenItem:
    kind: str           # "invoice" or "settlement"
    obj: object
    number: str
    date: date
    due_date: date | None
    total: Decimal
    due: Decimal

    @property
    def key(self):
        return f"{'i' if self.kind == 'invoice' else 's'}{self.obj.pk}"

    @property
    def sold_on(self):
        return str(self.obj.order.sold_on) if self.kind == "invoice" else SETTLEMENT

    @property
    def overdue(self):
        return bool(self.due_date and self.due_date < timezone.localdate())


def partner_invoices(store, partner):
    return Invoice.objects.filter(store=store, order__consignment_partner=partner).exclude(
        order__order_type="opening")


def _settlement_date(settlement):
    return timezone.localdate(settlement.invoiced_at) if settlement.invoiced_at else settlement.period_end


def open_items(store, partner):
    """What the mitra still owes, oldest due first."""
    items = []
    invoices = partner_invoices(store, partner).filter(status__in=OPEN).select_related("order").prefetch_related(
        "payments", "credit_notes")
    for invoice in invoices:
        if invoice.amount_due > 0:
            items.append(OpenItem("invoice", invoice, invoice.number, invoice.issued_on, invoice.due_date,
                invoice.total, invoice.amount_due))
    for settlement in Settlement.objects.filter(store=store, partner=partner, status__in=SETTLEMENT_OPEN):
        if settlement.balance_due > 0:
            items.append(OpenItem("settlement", settlement, settlement.invoice_number or "Settlement",
                _settlement_date(settlement), settlement.due_date, settlement.total_due, settlement.balance_due))
    return sorted(items, key=lambda item: (item.due_date or item.date, item.date, item.number))


def _settlement_events(store, partner):
    for settlement in Settlement.objects.filter(store=store, partner=partner, status__in=BILLED).prefetch_related(
            "payments"):
        period = f"{settlement.period_start:%d/%m/%Y} – {settlement.period_end:%d/%m/%Y}"
        yield (_settlement_date(settlement), 0, "settlement", settlement.invoice_number or "Settlement",
            f"Settlement konsinyasi {period}", settlement.total_due, ZERO, None)
        for payment in settlement.payments.all():
            if payment.voided:
                continue
            text = f"Pembayaran · {payment.get_method_display()}" + (f" · {payment.reference}" if payment.reference
                else "")
            yield (payment.payment_date, 1, "payment", settlement.invoice_number or "Settlement", text, ZERO,
                payment.amount, None)


def statement(store, partner, start, end):
    """The mitra's account over a period. ``channels`` splits its four totals per marketplace (one mitra selling on
    Shopee, Tokopedia… is one account); the rows add up to the statement, a payment under its invoice's marketplace."""
    invoices = partner_invoices(store, partner)
    events = list(invoice_events(invoices)) + list(_settlement_events(store, partner))
    result = build(store, partner, start, end, events=events)
    sold_on = {invoice.pk: str(invoice.order.sold_on) for invoice in invoices.select_related("order")}
    rows = {}
    for when, _order, _kind, _number, _text, debit, credit, link in events:
        if when > end:
            continue
        name = sold_on.get(link, SETTLEMENT)
        row = rows.setdefault(name, {"name": name, "opening": ZERO, "invoiced": ZERO, "received": ZERO, "closing": ZERO})
        row["closing"] += debit - credit
        if when < start:
            row["opening"] += debit - credit
        else:
            row["invoiced"] += debit
            row["received"] += credit
    for line in result.lines:
        line["sold_on"] = sold_on.get(line["invoice_id"], SETTLEMENT)
    result.channels = sorted((row for row in rows.values() if any(v for k, v in row.items() if k != "name")),
        key=lambda row: (row["name"] == SETTLEMENT, -row["invoiced"], row["name"]))
    return result


def auto_allocate(items, amount):
    """Oldest due first: ``{item.key: amount}``."""
    out, left = {}, Decimal(amount)
    for item in items:
        if left <= 0:
            break
        part = min(left, item.due)
        out[item.key] = part
        left -= part
    return out


@transaction.atomic
def receive(store, partner, *, date, amount, allocations, method=InvoicePayment.METHOD_TRANSFER, bank_account=None,
        reference="", note="", actor=None):
    """Record one payment from ``partner`` of ``amount`` spread as ``allocations`` (``{item key: amount}``).
    Returns ``(receipt or None, [SettlementPayment])``."""
    amount = Decimal(str(amount or 0))
    if amount <= 0:
        raise PartnerPaymentError("Jumlah yang diterima harus lebih dari nol.")
    if bank_account is not None and bank_account.store_id != store.id:
        raise PartnerPaymentError("Rekening tidak ditemukan.")
    items = {item.key: item for item in open_items(store, partner)}
    chosen = []
    for key, part in allocations.items():
        part = Decimal(str(part or 0))
        if part == 0:
            continue
        item = items.get(key)
        if item is None:
            raise PartnerPaymentError("Dokumen yang dipilih sudah tidak terbuka. Muat ulang halaman.")
        if part < 0:
            raise PartnerPaymentError(f"{item.number}: jumlah tidak boleh negatif.")
        if part > item.due:
            raise PartnerPaymentError(f"{item.number}: Rp{part:,.0f} melebihi sisa tagihan Rp{item.due:,.0f}."
                .replace(",", "."))
        chosen.append((item, part))
    allocated = sum((part for _item, part in chosen), ZERO)
    if not chosen:
        raise PartnerPaymentError("Pilih minimal satu invoice atau settlement yang dibayar.")
    if allocated != amount:
        raise PartnerPaymentError(f"Jumlah diterima Rp{amount:,.0f} harus sama dengan total alokasi "
            f"Rp{allocated:,.0f}.".replace(",", "."))
    invoices = [(item.obj, part) for item, part in chosen if item.kind == "invoice"]
    receipt = None
    if invoices:
        try:
            receipt = receive_payment(store, customer=None, buyer_name=partner.name[:160], date=date,
                amount=sum((part for _i, part in invoices), ZERO), method=method, allocations=invoices,
                reference=reference, bank_account=bank_account, note=note or f"Pembayaran mitra {partner.name}",
                keep_rest=False, actor=actor)
        except ReceiptError as error:
            raise PartnerPaymentError(str(error)) from error
    payments = []
    settlement_reference = (reference or (receipt.number if receipt else ""))[:200]
    for item, part in chosen:
        if item.kind != "settlement":
            continue
        try:
            payments.append(record_payment(item.obj, part, date, method=SETTLEMENT_METHOD.get(method, "other"),
                reference=settlement_reference, notes=note, recorded_by=actor, bank_account=bank_account,
                receipt=receipt))
        except SettlementError as error:
            raise PartnerPaymentError(f"{item.number}: {error}") from error
    return receipt, payments


def summary(store, partner):
    items = open_items(store, partner)
    return {"items": items, "open": sum((item.due for item in items), ZERO),
        "overdue": sum((item.due for item in items if item.overdue), ZERO),
        "invoices": sum(1 for item in items if item.kind == "invoice"),
        "settlements": sum(1 for item in items if item.kind == "settlement")}

