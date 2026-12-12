"""Uang muka pembelian: a down payment to a supplier before its bill.

Paying it:   Uang muka pembelian 1350 (debit) / bank (credit)          ``("supplier_advance", id)``
Using it:    Utang usaha 2300 (debit) / Uang muka pembelian (credit)   ``("bill_payment", id)``, a ``BillPayment``
             with ``advance`` set, so the bill's balance, status and aging work as for any payment
Paid back:   bank (debit) / Uang muka pembelian (credit)               ``("supplier_advance_refund", id)``

Worked example (``tests/test_supplier_advances.py``): DP 3.000.000 to PT Kain on PO/2026/0001; the bill of
5.550.000 arrives, 3.000.000 of the DP is taken off it (bill part paid, 2.550.000 left), the bank pays the rest.
A second DP of 1.000.000 that is not needed comes back as a refund. 1350 ends at zero.

Every posting is strict (a person chose the date). A refund and the use on a bill are undone by voiding the
bill payment (``unapply``); an advance is voided only while nothing was used or refunded."""
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .ledger import (
    CASH,
    SUPPLIER_ADVANCE,
    LedgerError,
    money,
    post_entry,
    register_backlog,
    reverse_source,
    unposted,
)
from .models import (
    Bill,
    BillPayment,
    PurchaseOrder,
    Supplier,
    SupplierAdvance,
    SupplierAdvanceRefund,
)


class AdvanceError(ValueError):
    pass


OPENING = "opening"   # method of an advance carried over from the old books (trial_balance.add_opening_supplier_advances)


def next_number(store, paid_on):
    prefix = f"UMP/{paid_on:%Y}/"
    last = SupplierAdvance.objects.filter(store=store, number__startswith=prefix).order_by("-number").first()
    return f"{prefix}{(int(last.number.rsplit('/', 1)[1]) + 1) if last else 1:04d}"


def _bank_code(bank_account):
    return bank_account.account.code if bank_account else CASH


def post_advance(advance, *, strict=False, actor=None):
    if advance.debit_note_id or advance.method == OPENING:
        return None   # a credit from a debit note (its entry booked it) or a Saldo awal row (the opening entry did)
    return post_entry(advance.store, date=advance.paid_on, strict=strict, actor=actor,
        source=("supplier_advance", advance.pk), memo=f"Uang muka {advance.number} ke {advance.supplier.name}",
        amounts={SUPPLIER_ADVANCE: advance.amount, _bank_code(advance.bank_account): -advance.amount})


def post_refund(refund, *, strict=False, actor=None):
    advance = refund.advance
    return post_entry(advance.store, date=refund.received_on, strict=strict, actor=actor,
        source=("supplier_advance_refund", refund.pk),
        memo=f"Pengembalian uang muka {advance.number} dari {advance.supplier.name}",
        amounts={_bank_code(refund.bank_account): refund.amount, SUPPLIER_ADVANCE: -refund.amount})


def _amount(value):
    try:
        amount = money(Decimal(value))
    except Exception as error:
        raise AdvanceError("Jumlah tidak terbaca.") from error
    if amount <= 0:
        raise AdvanceError("Jumlah harus lebih dari nol.")
    return amount


@transaction.atomic
def pay(store, *, supplier, amount, paid_on, bank_account=None, purchase_order=None, method="transfer",
        reference="", note="", actor=None):
    """Record a down payment leaving ``bank_account`` (Kas 1100 when empty) for ``supplier``."""
    amount = _amount(amount)
    if supplier is None or supplier.store_id != store.pk:
        raise AdvanceError("Pilih supplier.")
    if bank_account is not None and bank_account.store_id != store.pk:
        raise AdvanceError("Rekening tidak dikenal.")
    if paid_on > timezone.localdate():
        raise AdvanceError("Tanggal bayar tidak boleh di masa depan.")
    if purchase_order is not None:
        if purchase_order.store_id != store.pk or purchase_order.supplier_id != supplier.pk:
            raise AdvanceError("Pesanan pembelian itu bukan milik supplier ini.")
        if purchase_order.status == PurchaseOrder.CLOSED:
            raise AdvanceError(f"Pesanan {purchase_order.number} sudah ditutup.")
    advance = SupplierAdvance.objects.create(store=store, supplier=supplier, purchase_order=purchase_order,
        number=next_number(store, paid_on), paid_on=paid_on, amount=amount, bank_account=bank_account,
        method=(method or "transfer")[:20], reference=(reference or "")[:120], note=(note or "")[:200],
        created_by=actor)
    try:
        post_advance(advance, strict=True, actor=actor)
    except LedgerError as error:
        raise AdvanceError(str(error)) from error
    return advance


def credit_from_note(note, *, actor=None):
    """The part of ``note`` above what its (paid) bill still owed, kept as a credit with the supplier."""
    return SupplierAdvance.objects.create(store=note.store, supplier=note.supplier, debit_note=note,
        number=next_number(note.store, note.note_date), paid_on=note.note_date, amount=note.credit_amount,
        method="debit_note", reference=note.number, note=f"Kredit dari nota debit {note.number}"[:200],
        created_by=actor)


def _status(bill):
    bill = Bill.objects.get(pk=bill.pk)
    bill.status = (Bill.STATUS_PAID if bill.amount_due <= 0
        else Bill.STATUS_PARTIAL if bill.amount_paid or bill.amount_credited else Bill.STATUS_OPEN)
    bill.save(update_fields=["status"])
    return bill


@transaction.atomic
def apply(bill, advance, amount, *, on, actor=None):
    """Take ``amount`` of ``advance`` off ``bill``: a bill payment without money, 2300 / 1350."""
    from .payables import UNPOSTED_STATUSES, post_bill
    amount = _amount(amount)
    bill = Bill.objects.select_for_update().select_related("supplier").get(pk=bill.pk)
    advance = SupplierAdvance.objects.select_for_update().select_related("supplier").get(pk=advance.pk)
    if advance.store_id != bill.store_id or advance.supplier_id != bill.supplier_id:
        raise AdvanceError("Uang muka hanya bisa dipakai untuk tagihan supplier yang sama.")
    if advance.is_void:
        raise AdvanceError(f"Uang muka {advance.number} sudah dibatalkan.")
    if bill.status in UNPOSTED_STATUSES:
        raise AdvanceError("Tagihan ini tidak bisa dibayar.")
    if bill.currency:
        raise AdvanceError("Tagihan mata uang asing belum bisa dibayar dengan uang muka.")
    if amount > advance.remaining:
        raise AdvanceError(f"Sisa uang muka {advance.number} tinggal {advance.remaining:,.0f}.".replace(",", "."))
    if amount > bill.amount_due:
        raise AdvanceError(f"Melebihi sisa tagihan ({bill.amount_due:,.0f}).".replace(",", "."))
    if on < advance.paid_on:
        raise AdvanceError("Tanggal pemakaian tidak boleh sebelum uang muka dibayar.")
    payment = BillPayment.objects.create(bill=bill, paid_on=on, amount=amount, method="advance", advance=advance,
        reference=advance.number, note=f"Dari uang muka {advance.number}", recorded_by=actor)
    try:
        post_bill(bill, actor=actor)
        from .payables import post_bill_payment
        post_bill_payment(payment, strict=True, actor=actor)
    except LedgerError as error:
        raise AdvanceError(str(error)) from error
    _status(bill)
    return payment


@transaction.atomic
def unapply(payment, *, reason, actor=None):
    """Undo the use of an advance on a bill: the entry is reversed, the payment row removed (the audit log keeps
    it), the bill reopens and the advance has that amount again."""
    payment = BillPayment.objects.select_for_update(of=("self",)).select_related("bill", "advance").get(pk=payment.pk)
    if not payment.advance_id:
        raise AdvanceError("Pembayaran ini bukan dari uang muka.")
    if len((reason or "").strip()) < 5:
        raise AdvanceError("Tulis alasan pembatalan (minimal 5 huruf).")
    bill = payment.bill
    try:
        reverse_source(bill.store, "bill_payment", payment.pk, strict=True, actor=actor,
            memo=f"Batal pakai uang muka {payment.advance.number} untuk tagihan {bill.number}".strip())
    except LedgerError as error:
        raise AdvanceError(str(error)) from error
    payment.delete()
    return _status(bill)


def _matched(source_type, pk):
    from .models import BankStatementLine
    return BankStatementLine.objects.filter(matched_line__entry__source_type=source_type,
        matched_line__entry__source_id=str(pk), matched_line__entry__superseded=False).exists()


@transaction.atomic
def refund(advance, amount, *, received_on, bank_account=None, note="", actor=None):
    """The supplier pays back part or all of what is left of ``advance``."""
    amount = _amount(amount)
    advance = SupplierAdvance.objects.select_for_update().select_related("supplier").get(pk=advance.pk)
    if advance.is_void:
        raise AdvanceError(f"Uang muka {advance.number} sudah dibatalkan.")
    if amount > advance.remaining:
        raise AdvanceError(f"Sisa uang muka {advance.number} tinggal {advance.remaining:,.0f}.".replace(",", "."))
    if received_on < advance.paid_on or received_on > timezone.localdate():
        raise AdvanceError("Tanggal terima harus antara tanggal uang muka dan hari ini.")
    if bank_account is not None and bank_account.store_id != advance.store_id:
        raise AdvanceError("Rekening tidak dikenal.")
    row = SupplierAdvanceRefund.objects.create(advance=advance, received_on=received_on, amount=amount,
        bank_account=bank_account, note=(note or "")[:200], created_by=actor)
    try:
        post_refund(row, strict=True, actor=actor)
    except LedgerError as error:
        raise AdvanceError(str(error)) from error
    return row


@transaction.atomic
def void(advance, *, reason, actor=None):
    """Cancel a down payment recorded by mistake: only while none of it was used or paid back."""
    advance = SupplierAdvance.objects.select_for_update().select_related("supplier").get(pk=advance.pk)
    if advance.is_void:
        raise AdvanceError("Uang muka ini sudah dibatalkan.")
    if len((reason or "").strip()) < 5:
        raise AdvanceError("Tulis alasan pembatalan (minimal 5 huruf).")
    if advance.debit_note_id:
        raise AdvanceError("Kredit ini berasal dari nota debit; batalkan nota debitnya.")
    if advance.applications.exists():
        raise AdvanceError("Uang muka ini sudah dipakai untuk tagihan. Batalkan pemakaiannya dulu di halaman tagihan.")
    if advance.refunds.exists():
        raise AdvanceError("Sebagian uang muka ini sudah dikembalikan supplier; tidak bisa dibatalkan.")
    if _matched("supplier_advance", advance.pk):
        raise AdvanceError("Pembayaran ini sudah dicocokkan dengan mutasi bank. Batalkan pencocokannya dulu di "
            "Rekonsiliasi bank.")
    if advance.method != OPENING:   # a Saldo awal row booked nothing of its own: voiding it only takes the row away
        try:
            reverse_source(advance.store, "supplier_advance", advance.pk, strict=True, actor=actor,
                memo=f"Pembatalan uang muka {advance.number} ke {advance.supplier.name}")
        except LedgerError as error:
            raise AdvanceError(str(error)) from error
    advance.voided_at, advance.voided_by, advance.void_reason = timezone.now(), actor, reason.strip()[:200]
    advance.save(update_fields=["voided_at", "voided_by", "void_reason"])
    return advance


def live(store):
    return (SupplierAdvance.objects.filter(store=store, voided_at__isnull=True)
        .select_related("supplier", "purchase_order").prefetch_related("applications", "refunds"))


def open_for(supplier):
    """The supplier's advances with something left, oldest first (the order they are used in)."""
    rows = live(supplier.store).filter(supplier=supplier).order_by("paid_on", "created_at")
    return [a for a in rows if a.remaining > 0]


def open_total(store, supplier=None):
    rows = live(store)
    if supplier is not None:
        rows = rows.filter(supplier=supplier)
    return sum((a.remaining for a in rows), Decimal(0))


@register_backlog
def post_unposted_advances():
    posted = 0
    for advance in unposted(SupplierAdvance.objects.filter(voided_at__isnull=True, debit_note__isnull=True)
            .exclude(method=OPENING).select_related("supplier", "bank_account__account", "store"), "supplier_advance"):
        posted += bool(post_advance(advance))
    for row in unposted(SupplierAdvanceRefund.objects.select_related("advance__supplier", "advance__store",
            "bank_account__account"), "supplier_advance_refund"):
        posted += bool(post_refund(row))
    return posted


__all__ = ["AdvanceError", "Supplier", "apply", "open_for", "open_total", "pay", "refund", "unapply", "void"]
