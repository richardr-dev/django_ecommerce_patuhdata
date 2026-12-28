"""
Settlement service layer — all business logic for creating, transitioning,
and reconciling consignment settlements.

Rules enforced here (not in views):
- Lines are locked once status is confirmed.
- Status transitions follow Settlement.TRANSITIONS.
- Invoice number is gap-free per store-year, assigned at invoiced status.
- Payment cannot exceed total_due.
- Recalculate totals whenever lines change (before confirmed).
"""
from datetime import date as date_type
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.orders.models import Order
from apps.shops.currency import angka
from apps.shops.dates import local_day
from apps.shops.models import AuditLog, Store

from .models import ConsignmentPartner, Settlement, SettlementLine, SettlementPayment


class SettlementError(ValueError):
    pass


# ── Partner ───────────────────────────────────────────────────────────────────


# ── Settlement creation ───────────────────────────────────────────────────────

MITRA_REPORT = "mitra"   # Order.payment_method of a sale typed on "Catat penjualan mitra"


@transaction.atomic
def create_settlement(store: Store, partner: ConsignmentPartner,
                      period_start: date_type, period_end: date_type,
                      created_by=None, notes: str = "") -> Settlement:
    """Create a draft settlement for a partner/period.

    Does NOT auto-add lines — call add_sell_through_orders() after creation.
    """
    if period_end < period_start:
        raise SettlementError("Tanggal akhir periode tidak boleh sebelum tanggal mulai.")

    # Prevent overlapping non-closed settlements for same partner
    overlap = Settlement.objects.filter(
        store=store, partner=partner,
        period_start__lte=period_end, period_end__gte=period_start,
    ).exclude(status=Settlement.STATUS_CLOSED).exists()
    if overlap:
        raise SettlementError(
            f"Sudah ada settlement aktif untuk {partner.name} yang periodenya tumpang tindih."
        )

    settlement = Settlement.objects.create(
        store=store, partner=partner,
        period_start=period_start, period_end=period_end,
        notes=notes, created_by=created_by,
    )
    return settlement


def mitra_total(order):
    """What the mitra owes for the goods of one sell-through order. A sale typed on "Catat penjualan mitra" is billed
    exactly as typed (its prices less its discount). Any other order is priced from the mitra's list, and its discount
    is not taken off: that one was given to the end buyer, not to the mitra."""
    items = order.items.all()
    if order.payment_method == MITRA_REPORT:
        return sum((item.line_total for item in items), Decimal(0)) - order.discount
    return sum(((item.effective_ab_shop_price or item.unit_price) * item.quantity for item in items), Decimal(0))


@transaction.atomic
def add_sell_through_orders(settlement: Settlement, order_ids: list) -> int:
    """Add sell-through orders to a draft/revised settlement. Returns count added."""
    if settlement.is_locked:
        raise SettlementError("Settlement sudah dikonfirmasi. Lines tidak bisa diubah.")

    added = 0
    for order in Order.objects.filter(
        pk__in=order_ids,
        store=settlement.store,
        order_type__in=["reseller_sell_in", "reseller_sell_through"],
    ).prefetch_related("items"):
        # Skip orders already in another confirmed settlement
        if hasattr(order, "settlement_line") and order.settlement_line.settlement_id != settlement.id:
            existing = order.settlement_line.settlement
            if existing.is_locked:
                continue

        # Compute the mitra total for this order
        ab_total = mitra_total(order)
        SettlementLine.objects.update_or_create(
            settlement=settlement, order=order,
            defaults={
                "description": f"{order.invoice_number or str(order.id)[:8]} · {order.customer_name}",
                "sale_date": local_day(order.created_at),
                "ab_shop_source": order.ab_shop_source,
                "line_total": ab_total,
                "shipping_contribution": order.shipping_cost,
            },
        )
        added += 1

    _refresh_totals(settlement)
    return added


def _refresh_totals(settlement: Settlement):
    settlement.recalculate_totals()
    settlement.save(update_fields=["subtotal", "shipping_total", "total_due", "updated_at"])


# ── Status transitions ────────────────────────────────────────────────────────

def needs_payment(settlement, new_status):
    """Paid and partly paid come from recorded payments, never from the status box: the money would still be owed in
    the books. The one exception is a bill of zero, which no payment can close."""
    return new_status == Settlement.STATUS_PARTIAL or (
        new_status == Settlement.STATUS_PAID and settlement.amount_paid < settlement.total_due)


def _lock(settlement):
    """Read status and paid amount again under a row lock, so two people (or two clicks) work one after the other."""
    now = Settlement.objects.select_for_update().get(pk=settlement.pk)
    settlement.status, settlement.amount_paid = now.status, now.amount_paid


@transaction.atomic
def transition(settlement: Settlement, new_status: str, actor=None,
               notes: str = "", dispute_reason: str = "") -> Settlement:
    """Move settlement to new_status, enforcing the transition rules."""
    _lock(settlement)
    if not settlement.can_transition_to(new_status):
        raise SettlementError(
            f"Tidak bisa mengubah status dari '{settlement.get_status_display()}' "
            f"ke '{dict(Settlement.STATUS_CHOICES).get(new_status, new_status)}'."
        )

    if needs_payment(settlement, new_status):
        raise SettlementError("Status bayar mengikuti pembayaran: isi Catat pembayaran, statusnya berubah sendiri.")

    if new_status == Settlement.STATUS_DISPUTED and not dispute_reason:
        raise SettlementError("Alasan dispute wajib diisi.")

    now = timezone.now()
    update_fields = ["status", "updated_at"]

    settlement.status = new_status

    if new_status == Settlement.STATUS_DISPUTED:
        settlement.dispute_reason = dispute_reason
        update_fields.append("dispute_reason")

    if new_status == Settlement.STATUS_CONFIRMED:
        settlement.confirmed_at = now
        update_fields.append("confirmed_at")

    if new_status == Settlement.STATUS_INVOICED:
        settlement.invoice_number = _next_invoice_number(settlement.store)
        settlement.invoiced_at = now
        from datetime import timedelta
        settlement.due_date = timezone.localdate() + timedelta(days=settlement.partner.payment_term_days)
        update_fields += ["invoice_number", "invoiced_at", "due_date"]

    if new_status == Settlement.STATUS_CLOSED:
        settlement.closed_at = now
        update_fields.append("closed_at")

    if notes:
        settlement.internal_notes = (settlement.internal_notes + "\n" + notes).strip()
        update_fields.append("internal_notes")

    settlement.save(update_fields=update_fields)

    if new_status == Settlement.STATUS_INVOICED:
        from .consignment import record_settlement_sales
        record_settlement_sales(settlement, actor=actor)

    if actor:
        store = settlement.store
        AuditLog.objects.create(
            store=store, actor=actor,
            action="settlement.status_changed",
            object_type="Settlement", object_id=str(settlement.id),
            details={"to": new_status, "invoice": settlement.invoice_number},
        )

    return settlement


def _next_invoice_number(store) -> str:
    """Gap-free invoice number: SINV-YYYY-NNNNN per store."""
    from datetime import date
    year = date.today().year
    prefix = f"SINV-{year}-"
    last = (Settlement.objects.filter(store=store, invoice_number__startswith=prefix)
            .order_by("-invoice_number")
            .values_list("invoice_number", flat=True).first())
    seq = 1
    if last:
        try:
            seq = int(last.split("-")[-1]) + 1
        except (ValueError, IndexError):
            seq = 1
    return f"{prefix}{seq:05d}"


# ── Payments ──────────────────────────────────────────────────────────────────

@transaction.atomic
def record_payment(settlement: Settlement, amount: Decimal, payment_date: date_type,
                   method: str = "bank_transfer", reference: str = "",
                   notes: str = "", recorded_by=None, bank_account=None, receipt=None) -> SettlementPayment:
    """Record a payment from the partner. Updates settlement.amount_paid and status."""
    _lock(settlement)
    if settlement.status not in (Settlement.STATUS_INVOICED, Settlement.STATUS_PARTIAL,
                                  Settlement.STATUS_PAID):
        raise SettlementError("Payment hanya bisa dicatat setelah settlement ditagih (invoiced).")

    if amount <= Decimal(0):
        raise SettlementError("Jumlah payment harus lebih dari 0.")

    new_total_paid = settlement.amount_paid + amount
    if new_total_paid > settlement.total_due:
        raise SettlementError(
            f"Total pembayaran (Rp{angka(new_total_paid)}) melebihi total tagihan "
            f"(Rp{angka(settlement.total_due)})."
        )

    payment = SettlementPayment.objects.create(
        settlement=settlement, amount=amount, payment_date=payment_date,
        method=method, reference=reference, notes=notes, recorded_by=recorded_by,
        bank_account=bank_account, receipt=receipt,
    )

    settlement.amount_paid = new_total_paid
    new_status = (Settlement.STATUS_PAID if new_total_paid >= settlement.total_due
                  else Settlement.STATUS_PARTIAL)
    settlement.status = new_status
    settlement.save(update_fields=["amount_paid", "status", "updated_at"])
    from .consignment import post_settlement_payment
    post_settlement_payment(payment, actor=recorded_by)

    return payment


@transaction.atomic
def void_payment(payment: SettlementPayment, *, actor=None, reason: str = "") -> SettlementPayment:
    """Undo a payment recorded by mistake: its entry is reversed (Kas/bank back to Piutang usaha), the
    settlement's ``amount_paid`` drops and its status follows (Lunas → Dibayar sebagian → Sudah ditagih).
    The payment row stays, marked void. Refused on a closed settlement, in a closed period, and when the
    payment is matched to a bank statement line (undo the match first)."""
    from apps.accounting.bank import is_matched
    from apps.accounting.ledger import LedgerError, reverse_source

    payment = SettlementPayment.objects.select_for_update().get(pk=payment.pk)
    if payment.voided:
        return payment
    settlement = Settlement.objects.select_for_update().get(pk=payment.settlement_id)
    if settlement.status == Settlement.STATUS_CLOSED:
        raise SettlementError("Settlement ini sudah ditutup; pembayarannya tidak bisa dibatalkan.")
    if is_matched(entry__source_type="settlement_payment",
            entry__source_id=str(payment.pk), entry__superseded=False):
        raise SettlementError("Pembayaran ini sudah dicocokkan dengan mutasi bank. Batalkan pencocokannya dulu "
            "di Rekonsiliasi bank.")
    try:
        reverse_source(settlement.store, "settlement_payment", payment.pk, strict=True, actor=actor,
            memo=f"Pembatalan pembayaran mitra {settlement.partner.name} · {settlement.invoice_number}")
    except LedgerError as error:
        raise SettlementError(str(error)) from error
    payment.voided_at, payment.voided_by, payment.void_reason = timezone.now(), actor, reason[:200]
    payment.save(update_fields=["voided_at", "voided_by", "void_reason"])
    paid = sum((p.amount for p in settlement.payments.filter(voided_at__isnull=True)), Decimal(0))
    settlement.amount_paid = paid
    settlement.status = (Settlement.STATUS_PAID if paid >= settlement.total_due else
        Settlement.STATUS_PARTIAL if paid > 0 else Settlement.STATUS_INVOICED)
    settlement.save(update_fields=["amount_paid", "status", "updated_at"])
    return payment
