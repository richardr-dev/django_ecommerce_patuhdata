"""Giro & cek mundur: paper that promises money on a later day.

A giro is not money until the bank pays it. While it waits nothing is posted: the invoice (or the supplier bill) stays
open in the books, and the giro only says when the money is expected (Proyeksi kas uses that date). Clearing it books
the ordinary documents: a customer receipt, or one payment per bill. A giro the bank refuses therefore has nothing to
reverse; the invoice was open all along.

Worked example: invoice Rp222.000, giro BCA of Rp222.000 due 30 days later. Until then Piutang usaha stays Rp222.000.
Cleared: receipt Rp222.000, bank / Piutang usaha. Refused: no entry at all, and the invoice can be collected again."""
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.shops.currency import angka

from .models import Giro, GiroLine, Invoice, InvoicePayment

ZERO = Decimal(0)


class GiroError(ValueError):
    pass


def reserved(field, ids):
    """``{invoice or bill id: amount}`` already promised by giros that have not cleared. ``field``: invoice / bill."""
    return dict(GiroLine.objects.filter(giro__status=Giro.OPEN, **{f"{field}__in": list(ids)}).order_by()
        .values_list(field).annotate(Sum("amount")))


def covered(invoice, today=None):
    """True when giros that are not late yet promise everything still owed on the invoice."""
    today = today or timezone.localdate()
    promised = GiroLine.objects.filter(invoice=invoice, giro__status=Giro.OPEN, giro__due_date__gte=today).aggregate(
        t=Sum("amount", default=0))["t"]
    return promised > 0 and promised >= invoice.amount_due


def _open_documents(store, direction, customer, name, supplier):
    if direction == Giro.OUT:
        from apps.accounting.payables import open_bills
        rows = open_bills(store, supplier_id=supplier.pk)
    else:
        from .receipts import open_invoices_for
        rows = open_invoices_for(store, customer, name)
    return [row for row in rows if not row.currency]     # foreign ones are settled at the day's rate, one by one


def open_documents(store, direction, *, customer=None, name="", supplier=None):
    """The open invoices or bills a new giro may be for, each with ``free``: what no other giro has promised."""
    rows = _open_documents(store, direction, customer, name, supplier)
    taken = reserved("bill" if direction == Giro.OUT else "invoice", [row.pk for row in rows])
    for row in rows:
        row.promised = taken.get(row.pk, ZERO)
        row.free = max(row.amount_due - row.promised, ZERO)
    return rows


@transaction.atomic
def record(store, *, direction, number, bank_name, amount, received_on, due_date, lines, customer=None, name="",
        supplier=None, kind="giro", bank_account=None, note="", actor=None):
    """Write down a giro. ``lines`` is ``[(invoice or bill id, amount)]``. An incoming giro may be larger than its
    lines (the rest becomes customer credit when it clears); an outgoing one is exactly its lines."""
    number, bank_name = " ".join(str(number or "").split()).upper()[:40], " ".join(str(bank_name or "").split()).upper()[:80]
    party = supplier.name if direction == Giro.OUT and supplier else (customer.name if customer else name)
    if direction not in (Giro.IN, Giro.OUT) or not party:
        raise GiroError("Pilih pelanggan atau supplier.")
    if not number or not bank_name:
        raise GiroError("Isi nomor dan bank giro.")
    if not received_on or not due_date:
        raise GiroError("Isi tanggal terima dan tanggal jatuh tempo.")
    if received_on > timezone.localdate():
        raise GiroError("Tanggal terima atau penyerahan tidak boleh di masa depan.")
    if due_date < received_on:
        raise GiroError("Jatuh tempo giro tidak boleh sebelum tanggal terima.")
    if any(Decimal(value) < 0 for _pk, value in lines):
        raise GiroError("Jumlah per dokumen tidak boleh negatif.")
    lines = [(str(pk), Decimal(value)) for pk, value in lines if Decimal(value) > 0]
    amount, total = Decimal(amount or 0), sum((value for _pk, value in lines), ZERO)
    if direction == Giro.OUT:
        if not lines:
            raise GiroError("Isi jumlah untuk minimal satu tagihan.")
        amount = total
    if amount <= 0:
        raise GiroError("Nilai giro harus lebih dari nol.")
    if total > amount:
        raise GiroError(f"Pembagian ke invoice (Rp{angka(total)}) melebihi nilai giro (Rp{angka(amount)}).")
    for account in filter(None, [bank_account]):
        if account.store_id != store.id:
            raise GiroError("Rekening tidak ditemukan.")
    # Locked, so two giros written at once cannot both promise the same balance.
    model = Invoice if direction == Giro.IN else _bill_model()
    list(model.objects.select_for_update().filter(store=store, pk__in=[pk for pk, _v in lines]))
    documents = {str(row.pk): row for row in open_documents(store, direction, customer=customer, name=name,
        supplier=supplier)}
    for pk, value in lines:
        row = documents.get(pk)
        if row is None:
            raise GiroError("Invoice atau tagihan itu tidak ditemukan atau sudah lunas.")
        if value > row.free:
            raise GiroError(f"{row.number or 'Tagihan'}: sisanya Rp{angka(row.free)}"
                + (f" (Rp{angka(row.promised)} sudah dijanjikan giro lain)." if row.promised else "."))
    try:
        with transaction.atomic():
            giro = Giro.objects.create(store=store, direction=direction, kind=kind if kind in dict(Giro.KINDS) else "giro",
                number=number, bank_name=bank_name, party_name=party[:160], customer=customer,
                supplier=supplier if direction == Giro.OUT else None, amount=amount, received_on=received_on,
                due_date=due_date, bank_account=bank_account, note=(note or "")[:200], created_by=actor)
    except IntegrityError as error:
        raise GiroError(f"Giro {bank_name} nomor {number} sudah dicatat.") from error
    field = "bill_id" if direction == Giro.OUT else "invoice_id"
    GiroLine.objects.bulk_create(GiroLine(giro=giro, amount=value, **{field: documents[pk].pk}) for pk, value in lines)
    return giro


def _bill_model():
    from apps.accounting.models import Bill
    return Bill


def _lock_open(giro):
    giro = Giro.objects.select_for_update().get(pk=giro.pk)
    if giro.status != Giro.OPEN:
        raise GiroError(f"Giro ini sudah {giro.get_status_display().lower()}.")
    return giro


def _check_day(giro, day):
    if not day or day > timezone.localdate():
        raise GiroError("Tanggalnya tidak boleh di masa depan.")
    if day < giro.received_on:
        raise GiroError("Tanggalnya tidak boleh sebelum giro diterima.")


@transaction.atomic
def clear(giro, *, on, bank_account=None, actor=None):
    """The bank paid it: book the receipt or the bill payments on that day."""
    giro = _lock_open(giro)
    _check_day(giro, on)
    if bank_account is None or bank_account.store_id != giro.store_id:
        raise GiroError("Pilih rekening tempat giro dicairkan.")
    if giro.direction == Giro.IN:
        giro.receipt = _receive(giro, on, bank_account, actor)
    else:
        _pay(giro, on, bank_account, actor)
    giro.status, giro.settled_on, giro.bank_account = Giro.CLEARED, on, bank_account
    giro.save(update_fields=["status", "settled_on", "bank_account", "receipt"])
    return giro


def _receive(giro, on, bank_account, actor):
    from .receipts import ReceiptError, receive_payment
    allocations = []
    for line in giro.lines.select_related("invoice").order_by("pk"):
        # Paid another way or credited meanwhile: only what is still owed; the rest becomes the customer's credit.
        open_now = line.invoice.amount_due if line.invoice.status not in (Invoice.STATUS_VOID, Invoice.STATUS_DRAFT) else ZERO
        if open_now > 0:
            allocations.append((line.invoice, min(line.amount, open_now)))
    try:
        return receive_payment(giro.store, customer=giro.customer, buyer_name=giro.party_name, date=on, amount=giro.amount,
            method=InvoicePayment.METHOD_OTHER, allocations=allocations, reference=giro.label[:120],
            bank_account=bank_account, note=giro.note, actor=actor)
    except ReceiptError as error:
        raise GiroError(str(error)) from error


def _pay(giro, on, bank_account, actor):
    from apps.accounting.supplier_notes import NoteError, pay_bills
    try:
        pay_bills([(line.bill, line.amount) for line in giro.lines.select_related("bill").order_by("pk")], paid_on=on,
            method="other", reference=giro.label[:120], actor=actor, bank_account=bank_account)
    except NoteError as error:
        raise GiroError(f"{error} Bila sisa tagihannya sudah berubah, batalkan giro ini lalu catat lagi dengan "
            "pembagian yang benar.") from error


@transaction.atomic
def bounce(giro, *, on, reason, actor=None):
    """The bank refused it. Nothing was booked, so the invoice or bill is simply still open."""
    giro = _lock_open(giro)
    _check_day(giro, on)
    return _end(giro, Giro.BOUNCED, reason, "Tulis alasan penolakan bank.", on)


@transaction.atomic
def void(giro, *, reason, actor=None):
    """Written down by mistake, or handed back."""
    return _end(_lock_open(giro), Giro.VOID, reason, "Tulis alasan pembatalan.", None)


def _end(giro, status, reason, missing, on):
    reason = (reason or "").strip()
    if not reason:
        raise GiroError(missing)
    giro.status, giro.reason, giro.settled_on = status, reason[:200], on
    giro.save(update_fields=["status", "reason", "settled_on"])
    return giro


@transaction.atomic
def undo_payment(giro, *, reason, actor=None):
    """An outgoing giro marked as cleared by mistake: every bill payment it made is undone, and the giro waits again.
    (An incoming one is undone by voiding its receipt, ``reopen_for``.)"""
    from apps.accounting.models import BillPayment
    from apps.accounting.payables import PayableError, void_payment
    giro = Giro.objects.select_for_update().get(pk=giro.pk)
    if giro.direction != Giro.OUT or giro.status != Giro.CLEARED:
        raise GiroError("Hanya giro ke supplier yang sudah cair yang bisa dibatalkan pencairannya.")
    payments = BillPayment.objects.filter(bill__in=giro.lines.values("bill"), paid_on=giro.settled_on,
        reference=giro.label[:120], method="other")
    try:
        for payment in payments.order_by("pk"):
            void_payment(payment, reason=reason, actor=actor, from_giro=True)
    except PayableError as error:
        raise GiroError(str(error)) from error
    giro.status, giro.settled_on = Giro.OPEN, None
    giro.save(update_fields=["status", "settled_on"])
    return giro


def reopen_for(receipt):
    """The receipt a giro became was voided: the giro waits again, to be cleared properly or marked refused."""
    Giro.objects.filter(receipt=receipt).update(status=Giro.OPEN, settled_on=None, receipt=None)


def waiting(store, direction=None):
    rows = Giro.objects.filter(store=store, status=Giro.OPEN)
    return rows.filter(direction=direction) if direction else rows
