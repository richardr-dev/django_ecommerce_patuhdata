"""A sales invoice is a final document once issued (ERP practice: SAP, Odoo, Accurate with "kunci transaksi").

With ``Store.lock_issued_invoices`` on (every installed company):

* the lines, amounts, invoice date and the buyer's tax identity (name, company, NPWP, address, linked customer) of an
  issued invoice never change. Only what does not touch the books or the faktur pajak may: due date, notes, reference,
  phone, salesperson, courier and resi, and which account a cash sale's money went into;
* a mistake is corrected by a credit note (part) or by **Batalkan & terbitkan ulang**: the invoice is voided with a
  reason and a new one is issued from its copy under a new number; the old one points to it (``replaced_by``).

For every company:

* voiding an invoice by hand needs a reason, kept on the invoice (``voided_at`` / ``voided_by`` / ``void_reason``);
* an invoice that received money is not voided while that money is on it: the payment is cancelled first
  (``void_payment``: its entry reversed, the invoice reopens), so cash is never taken back silently. The automatic
  payment of a cash sale and a marketplace / import payment go with the invoice as before.
"""
from django.db import transaction
from django.utils import timezone

from .models import Invoice, InvoicePayment
from .services import InvoiceError

LOCK_REASON = "invoice sudah terbit (Kunci invoice setelah terbit)"
MIN_REASON = 5


def locked_on_issue(invoice):
    """True when the company keeps issued invoices final and this one is issued (not a draft, not void)."""
    return bool(invoice.store.lock_issued_invoices) and invoice.status not in {Invoice.STATUS_DRAFT,
        Invoice.STATUS_VOID}


def identity_changes(invoice, *, buyer_label, buyer_npwp, buyer_address, issued_on, customer):
    """The tax-relevant fields an edit would change (labels, empty when none)."""
    changed = []
    if issued_on and issued_on != invoice.issued_on:
        changed.append("tanggal invoice")
    if (buyer_label or "").strip() != (invoice.buyer_name or "").strip():
        changed.append("nama pembeli / perusahaan")
    if (buyer_npwp or "")[:16] != (invoice.buyer_npwp or ""):
        changed.append("NPWP pembeli")
    if (buyer_address or "").strip()[:300] != (invoice.buyer_address or "").strip():
        changed.append("alamat pembeli")
    if customer is not None and customer.pk != invoice.order.customer_id:
        changed.append("pelanggan")
    return changed


def refuse_identity_change(invoice, **fields):
    changed = identity_changes(invoice, **fields)
    if changed:
        raise InvoiceError("Invoice yang sudah terbit tidak bisa diubah " + ", ".join(changed) + ". Gunakan "
            "\"Batalkan & terbitkan ulang\" di halaman invoice, atau nota kredit untuk mengoreksi jumlahnya.")


def money_payments(invoice):
    """Payments that are real money a person recorded on this invoice: everything except the automatic payment of a
    cash sale and a marketplace or sheet-import payment, which belong to the sale itself."""
    from .invoice_batch import IMPORT_PAYMENT_NOTE
    from .posting import SETTLED_ON_ISSUE
    return [p for p in invoice.payments.all() if p.note not in {SETTLED_ON_ISSUE, IMPORT_PAYMENT_NOTE}
        and p.method != InvoicePayment.METHOD_MARKETPLACE]


def check_void(invoice, reason):
    """Why a person may not void this invoice now (raises), before an approval is even asked."""
    reason = (reason or "").strip()
    if invoice.status == Invoice.STATUS_VOID:
        raise InvoiceError("Invoice ini sudah dibatalkan.")
    paid = money_payments(invoice)
    if paid:
        kinds = "penghapusan piutang" if all(p.method == InvoicePayment.METHOD_WRITEOFF for p in paid) else "pembayaran"
        raise InvoiceError(f"Invoice ini sudah punya {kinds} ({len(paid)}). Batalkan {kinds}nya dulu di Riwayat "
            "invoice, baru invoice bisa dibatalkan.")
    if invoice.credit_notes.exclude(status="void").exists():
        raise InvoiceError("Invoice ini punya nota kredit. Batalkan nota kreditnya lebih dulu.")
    if len(reason) < MIN_REASON:   # asked last: what blocks the void is said first
        raise InvoiceError("Tulis alasan pembatalan (minimal 5 huruf), misalnya \"salah harga, diterbitkan ulang\".")
    return reason


@transaction.atomic
def void_by_person(invoice, *, reason, actor=None, approved=False):
    """Void an invoice by hand: the checks above, then ``void_invoice`` (sale, stock and automatic payment reversed),
    and who / when / why kept on it."""
    from apps.accounting.ledger import LedgerError
    from apps.shops.audit import log as audit_log

    from .posting import void_invoice
    invoice = Invoice.objects.select_for_update().select_related("store", "order").get(pk=invoice.pk)
    reason = check_void(invoice, reason)
    try:
        void_invoice(invoice, actor=actor)
    except LedgerError as error:
        raise InvoiceError(str(error)) from error
    invoice.refresh_from_db()
    invoice.voided_at, invoice.voided_by, invoice.void_reason = timezone.now(), actor, reason[:300]
    invoice.save(update_fields=["voided_at", "voided_by", "void_reason"])
    audit_log(invoice.store, actor, "invoice.voided", invoice, total=invoice.total, reason=reason[:300],
        **({"approved": True} if approved else {}))
    return invoice


@transaction.atomic
def void_payment(payment, *, reason, actor=None):
    """Cancel one payment recorded on an invoice (wrong amount, wrong invoice, the transfer bounced): its entry is
    reversed and the row removed, the invoice reopens. Refused for a payment that is part of a receipt (void the
    receipt), one matched in bank reconciliation, and a marketplace or import payment."""
    from apps.accounting.ledger import LedgerError, live_entry, reverse_source
    from apps.accounting.models import BankStatementLine
    from apps.shops.audit import log as audit_log

    from .models import CustomerCredit
    from .posting import status_for
    payment = InvoicePayment.objects.select_for_update().select_related("invoice__store").get(pk=payment.pk)
    invoice = payment.invoice
    reason = (reason or "").strip()
    if len(reason) < MIN_REASON:
        raise InvoiceError("Tulis alasan pembatalan pembayaran (minimal 5 huruf).")
    if invoice.status == Invoice.STATUS_VOID:
        raise InvoiceError("Invoice ini sudah dibatalkan.")
    if payment not in money_payments(invoice):
        raise InvoiceError("Pembayaran ini bagian dari penjualannya (lunas saat terbit atau dari marketplace). "
            "Batalkan invoicenya bila penjualan itu memang tidak terjadi.")
    if payment.receipt_id:
        raise InvoiceError(f"Pembayaran ini bagian dari penerimaan {payment.receipt.number}. Batalkan "
            "penerimaannya di halaman penerimaan.")
    if payment.fx_difference:
        raise InvoiceError("Pembayaran valas dengan selisih kurs tidak dibatalkan satu per satu. Hubungi akuntan.")
    entry = live_entry(invoice.store, "invoice_payment", payment.pk)
    if entry and BankStatementLine.objects.filter(matched_line__entry=entry).exists():
        raise InvoiceError("Pembayaran ini sudah dicocokkan dengan mutasi bank. Batalkan pencocokannya dulu di "
            "Rekonsiliasi bank.")
    label = "Penghapusan piutang" if payment.method == InvoicePayment.METHOD_WRITEOFF else "Pembayaran"
    try:
        reverse_source(invoice.store, "invoice_payment", payment.pk, strict=True, actor=actor,
            memo=f"{label} {invoice.number} dibatalkan: {reason[:120]}")
    except LedgerError as error:
        raise InvoiceError(str(error)) from error
    CustomerCredit.objects.filter(payment=payment).update(voided=True)   # credit that paid it goes back to the buyer
    amount, paid_on, method = payment.amount, payment.paid_on, payment.method
    payment.delete()
    invoice.status = status_for(invoice)
    invoice.save(update_fields=["status"])
    audit_log(invoice.store, actor, "invoice.payment_voided", invoice, amount=amount, paid_on=str(paid_on),
        method=method, reason=reason[:300])
    return invoice


def set_lock(store, on, *, actor=None):
    from apps.shops.audit import log as audit_log
    on = bool(on)
    if store.lock_issued_invoices != on:
        store.lock_issued_invoices = on
        store.save(update_fields=["lock_issued_invoices"])
        audit_log(store, actor, "invoice_rules.lock_on" if on else "invoice_rules.lock_off", store)
    return on


def link_replacement(old, new, *, actor=None):
    """Batalkan & terbitkan ulang: the voided invoice points to the one issued in its place."""
    from apps.shops.audit import log as audit_log
    if old is None or old.store_id != new.store_id or old.status != Invoice.STATUS_VOID or old.replaced_by_id:
        return False
    Invoice.objects.filter(pk=old.pk).update(replaced_by=new)
    audit_log(new.store, actor, "invoice.reissued", new, replaces=old.number)
    return True


SNAPSHOT_FIELDS = [("issued_on", "Tanggal"), ("due_date", "Jatuh tempo"), ("buyer_name", "Pembeli"),
    ("buyer_npwp", "NPWP"), ("buyer_address", "Alamat"), ("notes", "Catatan"), ("discount", "Diskon"),
    ("shipping", "Ongkir"), ("total", "Total")]


def snapshot(invoice):
    """What an edit may change, as text: compared before and after so the history says exactly what changed."""
    from apps.shops.dates import tgl
    invoice = Invoice.objects.select_related("order", "salesperson", "warehouse").get(pk=invoice.pk)

    def shown(value):
        if value is None or value == "":
            return "-"
        if hasattr(value, "year") and hasattr(value, "day"):
            return tgl(value, year=True)
        return str(value)
    data = {label: shown(getattr(invoice, name)) for name, label in SNAPSHOT_FIELDS}
    order = invoice.order
    data.update({"Referensi": shown(order.external_order_id), "No. HP": shown(order.phone if order.phone != "-"
        else ""), "Kurir": shown(order.courier_code), "Resi": shown(order.tracking_number),
        "Penjual": shown(invoice.salesperson.name if invoice.salesperson_id else "")})
    data["Barang"] = "; ".join(f"{item.quantity.normalize():f} x {item.sku or item.description} @ "
        f"{item.unit_price.normalize():f}" for item in invoice.items.order_by("pk")) or "-"
    return data


def describe_changes(before, after):
    """'Jatuh tempo: 10 Des 2026 → 20 Des 2026 · Catatan: - → Kirim JNE' (empty when nothing changed)."""
    return " · ".join(f"{key}: {before.get(key, '-')} → {value}"[:300] for key, value in after.items()
        if before.get(key) != value)
