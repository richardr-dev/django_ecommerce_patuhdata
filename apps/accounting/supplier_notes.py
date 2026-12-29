"""Supplier side of a bill after it is booked: nota debit (goods or a charge sent back) and one payment
over several bills.

A debit note against bill B of supplier S, for returned goods:
    Utang usaha (debit)  /  Persediaan (credit, at the bill's price)  /  PPN masukan (credit, if B credited it)
and the returned units leave the shelf (``purchase_return`` movement); a size (``BillItem.variant``) leaves that
size's shelf, its warehouses in priority order, and a void puts it back on that size. For a non-goods bill the credit
goes to the bill's expense account and no stock moves. A non-PKP never credited PPN, so the whole
amount comes off the cost. The note lowers ``Bill.amount_due``; it cannot exceed what is unpaid, and
on a bill already paid the part above what is owed becomes a supplier credit (``supplier_advances.credit_from_note``,
Uang muka pembelian 1350), used on the supplier's next bill or paid back by the supplier."""
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Sum

from .ledger import (
    INPUT_VAT,
    PAYABLE,
    SUPPLIER_ADVANCE,
    LedgerError,
    money,
    post_entry,
    register_backlog,
    unposted,
)
from .models import Bill, BillItem, DebitNote, DebitNoteItem
from .payables import PayableError, _can_credit_input_vat, pay_bill


class NoteError(ValueError):
    pass


def next_number(store, note_date):
    prefix = f"DN/{note_date:%Y}/"
    last = DebitNote.objects.filter(store=store, number__startswith=prefix).order_by("-number").first()
    return f"{prefix}{(int(last.number.rsplit('/', 1)[1]) + 1) if last else 1:04d}"


def returned(bill_item):
    return bill_item.returns.filter(note__status="issued").aggregate(q=Sum("quantity", default=0))["q"]


def returnable(bill_item):
    """Units of this line that can still go back: received goods, or any unreturned quantity of a charge."""
    base = bill_item.received_quantity if bill_item.product_id else bill_item.quantity
    return Decimal(base) - returned(bill_item)


def post_debit_note(note, *, strict=False, actor=None):
    bill = note.bill
    vat = note.tax if _can_credit_input_vat(bill.store) else Decimal(0)
    return post_entry(bill.store, date=note.note_date, strict=strict, actor=actor, source=("debit_note", note.pk),
        cost_center=bill.cost_center, memo=f"Nota debit {note.number} {bill.supplier.name} {bill.number}".strip(),
        amounts={PAYABLE: note.total - note.credit_amount, SUPPLIER_ADVANCE: note.credit_amount,
            bill.category: -(note.total - vat), INPUT_VAT: -vat})


def _amount(item, qty):
    """What ``qty`` of a bill line cost: its share of the amount billed (a sak split into grams has a rounded price)."""
    return money(item.line_total * qty / item.quantity)


@transaction.atomic
def create_debit_note(bill, *, quantities, reason, note_date, actor=None):
    """``quantities`` maps a BillItem id to the quantity sent back."""
    from apps.orders.stock import StockError, follow_cost, stock_out
    bill = Bill.objects.select_for_update().get(pk=bill.pk)
    if bill.status in (Bill.STATUS_DRAFT, Bill.STATUS_VOID):
        raise NoteError("Tagihan ini tidak bisa diberi nota debit.")
    if bill.is_opening:
        raise NoteError("Tagihan saldo awal tidak memakai nota debit: bila sisanya salah, batalkan lalu catat lagi.")
    if bill.currency:
        raise NoteError(f"Nota debit untuk tagihan {bill.currency} belum didukung.")
    if not (reason or "").strip():
        raise NoteError("Tulis alasan retur.")
    picks = []
    for item in bill.items.select_for_update(of=("self",)).select_related("product", "variant"):
        qty = Decimal(quantities.get(item.pk, 0) or 0)
        if qty <= 0:
            continue
        if bill.category != "1400" and item.product_id:
            raise NoteError(f"{item.description}: barang pada tagihan non-persediaan tidak dikembalikan lewat stok.")
        if item.product_id and qty != int(qty):
            raise NoteError(f"{item.description}: jumlah retur harus bilangan bulat.")
        if qty > returnable(item):
            raise NoteError(f"{item.description}: retur {qty:g}, maksimal {returnable(item):g}"
                f"{' (hanya barang yang sudah diterima)' if item.product_id else ''}.")
        picks.append((item, qty))
    if not picks:
        raise NoteError("Isi jumlah retur untuk minimal satu baris.")
    subtotal = sum((_amount(item, qty) for item, qty in picks), Decimal(0))
    tax = money(subtotal * bill.tax / bill.subtotal) if bill.subtotal and bill.tax else Decimal(0)
    tax = Decimal(tax).quantize(Decimal(1), ROUND_HALF_UP)
    total = subtotal + tax
    credit = max(total - max(bill.amount_due, Decimal(0)), Decimal(0))   # paid already: the rest is a supplier credit
    note = DebitNote.objects.create(store=bill.store, supplier=bill.supplier, bill=bill, reason=reason.strip()[:200],
        number=next_number(bill.store, note_date), note_date=note_date, subtotal=subtotal, tax=tax, total=total,
        credit_amount=credit, created_by=actor)
    if credit:
        from .supplier_advances import credit_from_note
        credit_from_note(note, actor=actor)
    DebitNoteItem.objects.bulk_create(DebitNoteItem(note=note, bill_item=item, description=item.description, quantity=qty,
        unit_price=item.unit_price, line_total=_amount(item, qty)) for item, qty in picks)
    try:
        for item, qty in picks:
            if item.product_id:
                stock_out(store=bill.store, product=item.product, variant=item.variant, quantity=int(qty),
                    kind="purchase_return",
                    reason=f"Retur ke {bill.supplier.name} {note.number}"[:200], source=("debit_note", str(note.pk)),
                    unit_cost=item.unit_price, actor=actor)
                follow_cost(item.product, item.variant, -int(qty), item.unit_price)
        post_debit_note(note, strict=True, actor=actor)
    except (StockError, LedgerError) as error:
        raise NoteError(str(error)) from error
    bill = Bill.objects.get(pk=bill.pk)
    bill.status = (Bill.STATUS_PAID if bill.amount_due <= 0
        else Bill.STATUS_PARTIAL if bill.amount_paid or bill.amount_credited else Bill.STATUS_OPEN)
    bill.save(update_fields=["status"])
    return note


@transaction.atomic
def void_debit_note(note, *, reason, actor=None):
    """Undo a debit note made by mistake: the returned units go back on the shelf at the price they left at, the
    note's entry is reversed (Utang usaha up again, Persediaan / PPN masukan back), and the bill's balance reopens.
    The note stays, marked void, with who and why. Refused when the bill itself is void."""
    from django.utils import timezone

    from apps.orders.stock import follow_cost, stock_in

    from .ledger import reverse_source
    note = DebitNote.objects.select_for_update().select_related("bill", "bill__supplier").get(pk=note.pk)
    if note.status != DebitNote.ISSUED:
        raise NoteError("Nota debit ini sudah dibatalkan.")
    if not (reason or "").strip():
        raise NoteError("Tulis alasan pembatalan.")
    bill = Bill.objects.select_for_update().get(pk=note.bill_id)
    if bill.status == Bill.STATUS_VOID:
        raise NoteError("Tagihannya sudah dibatalkan; nota debitnya ikut tidak berlaku.")
    credit = getattr(note, "supplier_credit", None)
    if credit is not None and not credit.is_void:
        if credit.applications.exists() or credit.refunds.exists():
            raise NoteError(f"Kredit supplier {credit.number} dari nota ini sudah dipakai atau dikembalikan. Batalkan "
                "pemakaiannya dulu.")
        credit.voided_at, credit.voided_by = timezone.now(), actor
        credit.void_reason = f"Nota debit {note.number} dibatalkan"[:200]
        credit.save(update_fields=["voided_at", "voided_by", "void_reason"])
    try:
        for line in note.items.select_related("bill_item__product", "bill_item__variant"):
            item = line.bill_item
            if item.product_id:
                stock_in(store=bill.store, product=item.product, variant=item.variant, quantity=int(line.quantity),
                    kind="purchase_return",
                    reason=f"Batal retur ke {bill.supplier.name} {note.number}"[:200],
                    source=("debit_note_void", str(note.pk)), unit_cost=line.unit_price, actor=actor)
                follow_cost(item.product, item.variant, int(line.quantity), line.unit_price)
        reverse_source(bill.store, "debit_note", note.pk, memo=f"Batal nota debit {note.number}", actor=actor)
    except LedgerError as error:
        raise NoteError(str(error)) from error
    note.status, note.voided_at, note.voided_by = DebitNote.VOID, timezone.now(), actor
    note.void_reason = reason.strip()[:200]
    note.save(update_fields=["status", "voided_at", "voided_by", "void_reason"])
    bill = Bill.objects.get(pk=bill.pk)
    bill.status = (Bill.STATUS_PAID if bill.amount_due <= 0
        else Bill.STATUS_PARTIAL if bill.amount_paid or bill.amount_credited else Bill.STATUS_OPEN)
    bill.save(update_fields=["status"])
    return note


@transaction.atomic
def pay_bills(allocations, *, paid_on, method="transfer", reference="", actor=None, bank_account=None):
    """One payment to a supplier spread over several of its bills: ``allocations`` is ``[(bill, amount)]``.
    Each bill gets its own payment and journal (so every bill settles on its own); all or nothing."""
    allocations = [(bill, Decimal(amount)) for bill, amount in allocations if Decimal(amount) > 0]
    if not allocations:
        raise NoteError("Isi jumlah bayar untuk minimal satu tagihan.")
    if len({bill.supplier_id for bill, _ in allocations}) != 1:
        raise NoteError("Satu pembayaran hanya untuk satu supplier.")
    payments = []
    for bill, amount in allocations:
        try:
            payments.append(pay_bill(bill, amount=amount, paid_on=paid_on, method=method, actor=actor,
                bank_account=bank_account, reference=reference))
        except PayableError as error:
            raise NoteError(f"{bill.number or str(bill.pk)[:8]}: {error}") from error
    return payments


@register_backlog
def post_unposted_debit_notes():
    posted = 0
    for note in unposted(DebitNote.objects.filter(status="issued").select_related("bill", "bill__supplier"), "debit_note"):
        posted += bool(post_debit_note(note))
    return posted


__all__ = ["BillItem", "NoteError", "create_debit_note", "pay_bills", "returnable", "void_debit_note"]
