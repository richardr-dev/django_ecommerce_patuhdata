"""Tukar faktur: hand a customer several invoices at once and keep the day they promise to pay.

The paper (tanda terima) lists the invoices with what is still owed on each. It is a record, not a money document:
nothing is posted, no due date moves, and the invoices are paid through Terima pembayaran as always. Whether it is
settled is read from its invoices, never stored, so it cannot disagree with them.

The promised day may be empty: the paper is usually printed before the visit and the customer names the day then."""
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch
from django.utils import timezone

from .models import Invoice, InvoiceHandover, InvoiceHandoverLine
from .numbering import next_number
from .receivables import OPEN

ZERO = Decimal(0)
AHEAD = 31      # a paper may be prepared for a visit at most this many days away
SOON = 7
STATES = [("ask", "Belum ada janji"), ("wait", "Menunggu bayar"), ("late", "Lewat janji"), ("done", "Selesai"),
    ("void", "Dibatalkan")]


class HandoverError(ValueError):
    pass


def owed(invoice):
    return invoice.amount_due if invoice.status in OPEN else ZERO


def rows(store):
    """The store's handovers with ``unpaid`` (an invoice on it is still open) and their invoices ready to add up."""
    unpaid = InvoiceHandoverLine.objects.filter(handover=OuterRef("pk"), invoice__status__in=OPEN)
    return InvoiceHandover.objects.filter(store=store).annotate(unpaid=Exists(unpaid)).prefetch_related(
        Prefetch("lines", queryset=InvoiceHandoverLine.objects.select_related("invoice").prefetch_related(
            "invoice__payments", "invoice__credit_notes").order_by("invoice__issued_on", "invoice__number")))


def in_state(found, state, today):
    """The part of ``rows()`` in one of ``STATES``."""
    if state == "void":
        return found.filter(status=InvoiceHandover.VOID)
    live = found.filter(status=InvoiceHandover.LIVE)
    if state == "done":
        return live.filter(unpaid=False)
    live = live.filter(unpaid=True)
    return {"ask": live.filter(promised_on=None), "wait": live.filter(promised_on__gte=today),
        "late": live.filter(promised_on__lt=today)}.get(state, live)


def describe(handover, today=None):
    """Put the figures of the moment on a handover: ``total`` on the paper, ``rest`` still owed, ``state``."""
    today = today or timezone.localdate()
    lines = list(handover.lines.all())
    for line in lines:
        line.rest = owed(line.invoice)
    handover.items, handover.total = lines, sum((line.amount for line in lines), ZERO)
    handover.rest = sum((line.rest for line in lines), ZERO)
    handover.all_paid = bool(lines) and all(line.invoice.status == Invoice.STATUS_PAID for line in lines)
    if handover.status == InvoiceHandover.VOID:
        handover.state = "void"
    elif not any(line.invoice.status in OPEN for line in lines):
        handover.state = "done"
    elif handover.promised_on is None:
        handover.state = "ask"
    else:
        handover.state = "late" if handover.promised_on < today else "wait"
    handover.late_days = (today - handover.promised_on).days if handover.state == "late" else 0
    return handover


def promises(store, today=None):
    """What Piutang pelanggan shows: promises already broken, then those of the coming week, oldest first."""
    today = today or timezone.localdate()
    found = in_state(rows(store), "", today).filter(promised_on__lte=today + timedelta(days=SOON))
    return [describe(row, today) for row in found.order_by("promised_on", "created_at")]


def live_on(invoice_ids):
    """``{invoice id: handover}`` for invoices that are on a paper still in force."""
    lines = InvoiceHandoverLine.objects.filter(invoice__in=list(invoice_ids), handover__status=InvoiceHandover.LIVE)
    return {line.invoice_id: line.handover for line in lines.select_related("handover").order_by("handover__created_at")}


def open_documents(store, customer, name):
    """The unpaid invoices of one customer, each with ``handover`` when it is already on a paper."""
    from .receipts import open_invoices_for
    found = [row for row in open_invoices_for(store, customer, name) if not row.currency]
    taken = live_on(row.pk for row in found)
    for row in found:
        row.handover = taken.get(row.pk)
    return found


def _check_promise(handed_on, promised_on):
    if promised_on and promised_on < handed_on:
        raise HandoverError("Janji bayar tidak boleh sebelum tanggal tukar faktur.")


@transaction.atomic
def create(store, *, customer, name, invoice_ids, handed_on, promised_on=None, received_by="", note="", actor=None):
    party = customer.name if customer else " ".join((name or "").split())
    if not party:
        raise HandoverError("Pilih pelanggan.")
    if not handed_on:
        raise HandoverError("Isi tanggal tukar faktur.")
    if handed_on > timezone.localdate() + timedelta(days=AHEAD):
        raise HandoverError(f"Tanggal tukar faktur paling jauh {AHEAD} hari dari sekarang.")
    _check_promise(handed_on, promised_on)
    wanted = {str(pk) for pk in invoice_ids}
    if not wanted:
        raise HandoverError("Centang minimal satu invoice.")
    known = [row.pk for row in open_documents(store, customer, party) if str(row.pk) in wanted]
    if len(known) != len(wanted):
        raise HandoverError("Ada invoice yang tidak ditemukan atau sudah lunas. Muat ulang halaman lalu pilih lagi.")
    # Locked, then read again: two papers written at once cannot both take the same invoice.
    list(Invoice.objects.select_for_update(of=("self",)).filter(store=store, pk__in=known).order_by("pk"))
    chosen = [row for row in open_documents(store, customer, party) if str(row.pk) in wanted]
    for row in chosen:
        if row.handover:
            raise HandoverError(f"{row.number} sudah ada di {row.handover.number}. Ubah janjinya di sana, atau batalkan "
                "tukar faktur itu dulu.")
    if len(chosen) != len(wanted):
        raise HandoverError("Ada invoice yang baru saja lunas. Muat ulang halaman lalu pilih lagi.")
    handover = InvoiceHandover.objects.create(store=store, number=next_number(store, "TF", handed_on), customer=customer,
        party_name=party[:160], handed_on=handed_on, promised_on=promised_on,
        received_by=" ".join((received_by or "").split())[:120], note=(note or "").strip()[:200], created_by=actor)
    InvoiceHandoverLine.objects.bulk_create(InvoiceHandoverLine(handover=handover, invoice=row, amount=row.amount_due)
        for row in chosen)
    return handover


def _lock_live(handover):
    handover = InvoiceHandover.objects.select_for_update().get(pk=handover.pk)
    if handover.status != InvoiceHandover.LIVE:
        raise HandoverError("Tukar faktur ini sudah dibatalkan.")
    return handover


@transaction.atomic
def promise(handover, *, promised_on, received_by=""):
    """The day the customer names, or a new one. Returns ``(handover, the day before)``."""
    handover = _lock_live(handover)
    if not promised_on:
        raise HandoverError("Isi tanggal janji bayar.")
    _check_promise(handover.handed_on, promised_on)
    before, handover.promised_on = handover.promised_on, promised_on
    handover.received_by = " ".join((received_by or "").split())[:120] or handover.received_by
    handover.save(update_fields=["promised_on", "received_by"])
    return handover, before


@transaction.atomic
def void(handover, *, reason):
    """Written by mistake, or the papers came back. The invoices may then go on another one."""
    handover = _lock_live(handover)
    reason = " ".join((reason or "").split())
    if not reason:
        raise HandoverError("Tulis alasan pembatalan.")
    handover.status, handover.reason = InvoiceHandover.VOID, reason[:200]
    handover.save(update_fields=["status", "reason"])
    return handover
