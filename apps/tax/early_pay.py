"""Syarat bayar cepat ("2/10 n/30"): pay the whole invoice within 10 days and take 2% off; otherwise the net amount is
due in 30. The terms are typed on the invoice (``Invoice.early_pay_percent`` / ``early_pay_days``, started from the
customer's) and book nothing by themselves.

The discount is taken, on request, as a credit note "Diskon bayar cepat" (reason ``discount``) worth the percentage of
what is **still due** at that moment, in whole rupiah, half up. It goes through the same note as a settlement discount
(``receipt_import._discount_note``), so the PPN inside the amount comes down with it and the invoice then settles for
the rest. One per invoice; after the last day, or once paid, voided or credited away, nothing is offered."""
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from .models import CreditNote, Invoice

LABEL = "Diskon bayar cepat"
OPEN = (Invoice.STATUS_ISSUED, Invoice.STATUS_PARTIAL, Invoice.STATUS_OVERDUE)


class EarlyPayError(Exception):
    pass


def clean_terms(percent, days):
    """``(percent, days)`` as stored: both or neither. A percent needs days, days alone mean nothing, 0-100 percent."""
    try:
        percent = Decimal(str(percent or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except ArithmeticError:
        raise EarlyPayError("Persen diskon bayar cepat tidak valid.") from None
    if percent < 0 or percent >= 100:
        raise EarlyPayError("Diskon bayar cepat harus antara 0 dan 100 persen.")
    if percent == 0:
        return Decimal(0), None
    days = int(days) if str(days or "").strip() else 0
    if days < 1:
        raise EarlyPayError("Isi batas hari diskon bayar cepat (mis. 10 hari).")
    return percent, days


def label(invoice):
    """"2/10 n/30" for the buyer's document, or "" when the invoice has no such terms."""
    if not invoice.early_pay_percent or not invoice.early_pay_days:
        return ""
    net = (invoice.due_date - invoice.issued_on).days if invoice.due_date else None
    text = f"{invoice.early_pay_percent.normalize():f}/{invoice.early_pay_days}"
    return f"{text} n/{net}" if net else text


def deadline(invoice):
    return invoice.issued_on + timedelta(days=invoice.early_pay_days) if invoice.early_pay_days else None


def taken(invoice):
    """The live early-payment note on this invoice, or None."""
    return invoice.credit_notes.filter(status=CreditNote.STATUS_ISSUED, notes__startswith=LABEL).first()


def available(invoice, on):
    """The discount (with PPN, whole rupiah) the buyer may take if the invoice is settled on ``on``: 0 when the terms
    do not apply (none, too late, not open, nothing due, or already taken)."""
    if not invoice.early_pay_percent or not invoice.early_pay_days or invoice.status not in OPEN:
        return Decimal(0)
    if on > deadline(invoice) or taken(invoice) is not None:
        return Decimal(0)
    due = invoice.amount_due
    amount = (due * invoice.early_pay_percent / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return min(amount, due) if amount > 0 else Decimal(0)


def apply(invoice, on, *, actor=None):
    """Take the early-payment discount as a credit note dated ``on``. Returns the note; raises ``EarlyPayError`` when
    the terms do not apply."""
    from django.db import transaction

    from .receipt_import import _discount_note
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if taken(invoice) is not None:
            raise EarlyPayError("Diskon bayar cepat sudah diambil untuk invoice ini.")
        if not invoice.early_pay_percent or not invoice.early_pay_days:
            raise EarlyPayError("Invoice ini tidak punya syarat bayar cepat.")
        if invoice.status not in OPEN:
            raise EarlyPayError("Diskon bayar cepat hanya untuk invoice yang masih ada sisa tagihannya.")
        if on > deadline(invoice):
            raise EarlyPayError(f"Batas diskon bayar cepat sudah lewat ({deadline(invoice):%d/%m/%Y}).")
        amount = available(invoice, on)
        if amount <= 0:
            raise EarlyPayError("Tidak ada sisa tagihan yang bisa didiskon.")
        return _discount_note(invoice, amount, on, actor, label(invoice), label=LABEL)
