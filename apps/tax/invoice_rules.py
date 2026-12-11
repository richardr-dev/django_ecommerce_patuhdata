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
    refuse_in_settled_masa(invoice, invoice.issued_on, doing="dibatalkan")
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


def set_backdate_days(store, value, *, actor=None):
    """The back-dating limit typed on Aturan invoice: whole days 0-365, empty = no limit."""
    from apps.shops.audit import log as audit_log
    value = (value or "").strip()
    if value and not value.isdigit():
        raise InvoiceError("Batas tanggal mundur harus angka hari, misalnya 7.")
    days = int(value) if value else None
    if days is not None and days > 365:
        raise InvoiceError("Batas tanggal mundur paling lama 365 hari.")
    if store.invoice_backdate_days != days:
        store.invoice_backdate_days = days
        store.save(update_fields=["invoice_backdate_days"])
        audit_log(store, actor, "invoice_rules.backdate_set", store, days=days if days is not None else "-")
    return days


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


# ── Back-dated invoices ───────────────────────────────────────────────────────────────────────────────────────────
BACKDATE_PERMISSION = "sales.backdate"
DEFAULT_BACKDATE_DAYS = 7


def check_backdate(store, actor, issued_on):
    """An invoice dated more than ``Store.invoice_backdate_days`` before today is refused unless the person may
    (``sales.backdate``); returns how many days back it is when that say-so was used (to log it), else None."""
    from apps.shops.dates import tgl
    from apps.shops.permissions import can
    limit = store.invoice_backdate_days
    if limit is None or issued_on is None:
        return None
    late = (timezone.localdate() - issued_on).days
    if late <= limit:
        return None
    if actor is not None and can(actor, store, BACKDATE_PERMISSION):
        return late
    raise InvoiceError(f"Tanggal invoice {tgl(issued_on)} sudah {late} hari lalu, lebih dari batas {limit} hari. "
        "Invoice mundur tanggal hanya boleh dibuat admin, manajer, atau keuangan.")


def log_backdate(store, actor, invoice, late):
    from apps.shops.audit import log as audit_log
    audit_log(store, actor, "invoice.backdated", invoice, days=late, limit=store.invoice_backdate_days)


# ── A credit sale belongs to a customer ───────────────────────────────────────────────────────────────────────────
def customer_for_credit(store, *, name, company_name="", phone="", npwp="", address="", actor=None):
    """Piutang is kept per customer (aging, statement, credit limit, reminders), so a Tempo invoice typed without
    picking a customer is linked to the customer of that name (one exact match, any case), else to a new one."""
    from apps.shops.audit import log as audit_log
    from apps.shops.models import Customer
    name = (name or "").strip()[:120]
    if not name or name == "Pelanggan":
        raise InvoiceError("Penjualan tempo harus atas nama pelanggan: pilih pelanggan atau isi nama pembeli.")
    found = list(Customer.objects.filter(store=store, name__iexact=name)[:2])
    if len(found) == 1:
        return found[0]
    if found:
        raise InvoiceError(f"Ada beberapa pelanggan bernama {name}. Pilih salah satu dari daftar supaya piutangnya "
            "masuk ke pelanggan yang benar.")
    customer = Customer.objects.create(store=store, name=name, company_name=(company_name or "").strip()[:160],
        phone=(phone or "").strip()[:30] if phone != "-" else "", npwp=(npwp or "")[:20],
        address=(address or "").strip() if address != "-" else "", status=Customer.STATUS_ACTIVE)
    audit_log(store, actor, "customer.created", customer, source="invoice_tempo")
    return customer


# ── Jejak audit invoice ───────────────────────────────────────────────────────────────────────────────────────────
AUDIT_ACTIONS = {
    "invoice.updated": "Diubah", "invoice.voided": "Dibatalkan", "invoice.payment_voided": "Pembayaran dibatalkan",
    "invoice.reissued": "Diterbitkan ulang", "invoice.backdated": "Tanggal mundur",
    "invoice.discount_override": "Diskon di atas batas", "invoice.credit_limit_override": "Melewati batas kredit",
    "invoice.credit_hold_override": "Melewati tahan kredit", "invoice.salesperson_set": "Penjual diganti",
    "invoice.early_pay_taken": "Diskon bayar cepat", "invoice.replaced_by_import": "Diganti impor",
    "credit_note.voided": "Nota kredit dibatalkan", "invoice_rules.lock_on": "Kunci invoice dinyalakan",
    "invoice_rules.lock_off": "Kunci invoice dimatikan", "customer.terms_updated": "Ketentuan pelanggan diubah",
}
DETAIL_LABELS = {"changes": "", "reason": "Alasan", "amount": "Jumlah", "days": "Hari mundur",
    "replaces": "Menggantikan", "total": "Total"}
MONEY_DETAILS = {"amount", "total"}


def audit_rows(store, start, end, *, action=""):
    """Exceptions on sales documents in a period, newest first: what changed after issue, who cancelled what and why,
    and every rule someone was allowed past. Each row names its document."""
    from apps.shops import currency
    from apps.shops.models import AuditLog

    from .models import CreditNote
    money = currency.for_store(store)
    logs = AuditLog.objects.filter(store=store, action__in=[action] if action in AUDIT_ACTIONS else list(
        AUDIT_ACTIONS), created_at__date__gte=start, created_at__date__lte=end).select_related("actor").order_by(
        "-created_at")
    logs = list(logs[:2000])
    invoices = {str(pk): number for pk, number in Invoice.objects.filter(store=store, pk__in=[
        row.object_id for row in logs if row.object_type == "Invoice"]).values_list("pk", "number")}
    notes = {str(pk): number for pk, number in CreditNote.objects.filter(store=store, pk__in=[
        row.object_id for row in logs if row.object_type == "CreditNote"]).values_list("pk", "number")}
    from apps.shops.models import Customer
    customers = {str(pk): name for pk, name in Customer.objects.filter(store=store, pk__in=[
        row.object_id for row in logs if row.object_type == "Customer"]).values_list("pk", "name")}
    rows = []
    for row in logs:
        details = row.details or {}
        if row.action == "customer.terms_updated" and not details.get("changes"):
            continue
        if row.action == "invoice.updated" and not details.get("changes"):
            continue   # an edit saved without a change, or one logged before changes were recorded
        number = {"Invoice": invoices, "CreditNote": notes, "Customer": customers}.get(row.object_type, {}).get(
            row.object_id, "")
        parts = [(f"{DETAIL_LABELS[key]}: " if DETAIL_LABELS[key] else "") + (money.format(details[key])
            if key in MONEY_DETAILS else str(details[key])) for key in DETAIL_LABELS if details.get(key) not in (None, "")]
        rows.append({"when": row.created_at, "who": row.actor.get_username() if row.actor else "Sistem",
            "what": AUDIT_ACTIONS[row.action], "action": row.action, "kind": row.object_type,
            "object_id": row.object_id, "number": number or "", "detail": " · ".join(parts)})
    return rows


# ── Approval before an invoice is issued ──────────────────────────────────────────────────────────────────────────
ISSUE_KIND = "invoice_issue"


class ApprovalNeeded(InvoiceError):
    """The invoice is above the company's ``invoice_issue`` threshold: it waits for a second person."""

    def __init__(self, total, store):
        from apps.shops import currency
        self.total = total
        super().__init__(f"Invoice {currency.for_store(store).format(total)} di atas batas persetujuan: perlu "
            "disetujui orang lain sebelum terbit. Simpan sebagai draft lalu Terbitkan dari daftar draft untuk "
            "mengajukannya.")


def check_issue_approval(store, invoice, actor):
    """Called once the invoice is built (its total known), inside the transaction: above the threshold it is undone,
    number included, and ``ApprovalNeeded`` says why."""
    from apps.accounting import approvals
    if approvals.required(store, ISSUE_KIND, invoice.total, actor):
        raise ApprovalNeeded(invoice.total, store)


def submit_issue(store, post, *, actor, total):
    """Park the form as a draft and ask for approval; the approver's yes issues it as the person who typed it."""

    from . import invoice_drafts
    draft = invoice_drafts.save(store, post, actor=actor)
    return ask_for_draft(store, draft, actor=actor, total=total)


WAITING = "Menunggu persetujuan sebelum terbit."


def ask_for_draft(store, draft, *, actor, total):
    """Ask approval for issuing a saved draft, once: a draft already waiting is not asked for twice."""
    from apps.accounting import approvals
    from apps.accounting.models import ApprovalRequest
    from apps.shops import currency

    from .models import InvoiceDraft
    InvoiceDraft.objects.filter(pk=draft.pk).update(error=WAITING)
    if ApprovalRequest.objects.filter(store=store, kind=ISSUE_KIND, status=ApprovalRequest.PENDING,
            payload__draft_id=draft.pk).exists():
        return draft
    approvals.submit(store, ISSUE_KIND, total, f"Terbitkan invoice untuk {draft.buyer_name or 'pelanggan'} "
        f"({currency.for_store(store).format(total)})", {"draft_id": draft.pk}, actor)
    return draft


def issue_approved(store, payload, actor):
    """The approval executor: the parked draft becomes the invoice, as the person who asked."""
    from apps.shops.audit import log as audit_log

    from . import invoice_drafts
    from .invoice_form_views import create_from_post
    from .models import InvoiceDraft
    draft = InvoiceDraft.objects.filter(store=store, pk=payload.get("draft_id")).first()
    if draft is None:
        raise InvoiceError("Draft invoice ini sudah tidak ada (dihapus atau sudah diterbitkan).")
    invoice = create_from_post(store, invoice_drafts.as_post(draft), actor=actor, approved=True)
    draft.delete()
    audit_log(store, actor, "invoice.created", invoice, number=invoice.number, total=invoice.total, approved=True)
    return invoice


# ── A masa whose PPN was deposited is closed for invoices ─────────────────────────────────────────────────────────
def ppn_settled(store, day):
    """True when Setor PPN is booked for the masa of ``day``."""
    from .spt import settlement
    return bool(day) and settlement(store, day.year, day.month) is not None


def refuse_in_settled_masa(invoice, *days, doing="diubah jumlah atau tanggalnya"):
    """An invoice with PPN in a masa already deposited (Setor PPN) keeps its figures: the SPT is filed on them."""
    if not invoice.tax:
        return
    for day in days:
        if ppn_settled(invoice.store, day):
            raise InvoiceError(f"PPN masa {day:%m/%Y} sudah disetor, jadi invoice ini tidak bisa {doing}. Buat nota "
                "kredit (masuk masa berjalan), atau batalkan Setor PPN masa itu dulu di SPT Masa PPN.")
