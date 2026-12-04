"""Keeps an imported marketplace order in step with the marketplace.

A sale is imported once, but the marketplace keeps changing it: shipped, completed, cancelled,
returned. Every later import (a file or the API) of the same order lands here. A cancellation or
return takes the sale back everywhere it was recorded: the stock goes back on the shelf, the
journal entries are reversed, and the invoice is voided. Each step is safe to repeat."""
import logging

from django.db import transaction

from apps.accounting.ledger import LedgerError, post_payment, reverse_source
from apps.orders.inventory import return_order_inventory
from apps.orders.models import Order, OrderStatusEvent
from apps.tax.models import CreditNote, Invoice
from apps.tax.posting import void_invoice

from .adapters import (
    PLATFORMS,
    STATE_CANCELLED,
    STATE_COMPLETED,
    STATE_RANK,
    STATE_RETURNED,
    STATE_SHIPPED,
)

logger = logging.getLogger(__name__)

# The Order status each marketplace state maps to.
ORDER_STATUS = {STATE_SHIPPED: "shipped", STATE_COMPLETED: "completed",
    STATE_CANCELLED: "cancelled", STATE_RETURNED: "returned"}
TERMINAL = {"cancelled", "returned", "refunded"}
REVERSING = {STATE_CANCELLED, STATE_RETURNED}


def _note(channel, state, text):
    label = PLATFORMS[channel.platform].label
    names = {STATE_CANCELLED: "dibatalkan", STATE_RETURNED: "dikembalikan",
        STATE_COMPLETED: "selesai", STATE_SHIPPED: "dikirim"}
    return f"{label}: pesanan {names.get(state, state)}" + (f" ({text})" if text else "")


def take_back_sale(order, *, reason, actor=None):
    """Undo everything a sale put on the books: stock, journal and invoice."""
    from apps.tax.credit_notes import CreditNoteError, void_credit_note
    for note in CreditNote.objects.filter(invoice__order=order).exclude(status="void"):
        try:  # the whole sale is undone below, so corrections to it go first
            void_credit_note(note, actor=actor)
        except CreditNoteError:
            logger.exception("credit note %s could not be voided with order %s", note.pk, order.pk)
    return_order_inventory(order, actor=actor, reason=reason)
    for payment in order.payment_transactions.filter(kind="payment", status="succeeded"):
        # Book it first if the worker has not yet, so the reversal leaves a complete trail.
        if not hasattr(payment, "journal_entry"):
            try:
                post_payment(payment)
            except LedgerError:
                logger.exception("ledger posting failed for payment %s", payment.pk)
                continue
        reverse_source(order.store, "payment", payment.pk, actor=actor,
            memo=f"Pembatalan penjualan #{str(order.id)[:8]} · {reason}")
    invoice = Invoice.objects.filter(order=order).exclude(status=Invoice.STATUS_VOID).first()
    if invoice:
        void_invoice(invoice, actor=actor)


@transaction.atomic
def sync_order_state(channel, order, data):
    """Apply the marketplace's current state to an order already imported. Returns True when
    anything changed. An order never moves backwards, and a cancelled or returned one is final."""
    order = Order.objects.select_for_update().get(pk=order.pk)
    state = data.state
    changed = False
    # The resi and the courier arrive later than the order: fill them in, and follow a changed resi.
    shipping = {name: value for name, value in (("tracking_number", data.tracking_number[:100]),
        ("shipping_service", data.courier[:80])) if value and getattr(order, name) != value}
    if shipping:
        for name, value in shipping.items():
            setattr(order, name, value)
        order.save(update_fields=list(shipping))
        changed = True
    if data.status_text and order.marketplace_status != data.status_text[:60]:
        order.marketplace_status = data.status_text[:60]
        order.save(update_fields=["marketplace_status"])
        changed = True
    if order.status in TERMINAL:
        return changed
    if state in REVERSING:
        take_back_sale(order, reason=_note(channel, state, data.status_text))
        order.status = ORDER_STATUS[state]
    elif state in ORDER_STATUS and STATE_RANK.get(state, 0) > _rank(order.status):
        order.status = ORDER_STATUS[state]
    else:
        return changed
    order.save(update_fields=["status"])
    OrderStatusEvent.objects.create(order=order, status=order.status,
        note=_note(channel, state, data.status_text))
    return True


def _rank(status):
    if status in {"shipped", "delivered"}:
        return STATE_RANK[STATE_SHIPPED]
    if status == "completed":
        return STATE_RANK[STATE_COMPLETED]
    return STATE_RANK["active"]


def apply_partial_returns(channel, order, data):
    """Credit the units the marketplace file says came back on an order that otherwise stands (Shopee "Returned
    quantity", TikTok "Sku Quantity of return"). One credit note per import that finds new returned units, at what
    the buyer paid per unit (the line's own discount and its share of the order's seller discount taken off),
    settled against the payout (``EXCESS_PLATFORM``: the marketplace refunds the buyer and pays the seller less).
    Units whose stock was taken go back on the shelf. Safe to repeat: units already credited on the invoice are
    never credited again. Returns the credit note made, or None."""
    from decimal import ROUND_DOWN, Decimal

    from django.utils import timezone

    from apps.orders.models import InventoryMovement
    from apps.tax.credit_notes import CreditNoteError, create_credit_note, credited_quantity
    from apps.tax.invoice_drafts import unit_credit
    from apps.tax.returns import _invoice_items

    from .models import ChannelOrder

    wanted = {}
    for line in data.lines:
        if line.returned > 0:
            key = line.sku.strip().lower()
            wanted[key] = wanted.get(key, 0) + line.returned
    if not wanted or data.state in REVERSING:
        return None
    order = Order.objects.get(pk=order.pk)
    if order.status in TERMINAL:
        return None
    invoice = Invoice.objects.filter(order=order).exclude(status__in=[Invoice.STATUS_VOID,
        Invoice.STATUS_DRAFT]).first()
    if invoice is None:
        return None   # the worker issues it later; the next import of the file credits the return
    scale = ((invoice.subtotal - invoice.discount) / invoice.subtotal) if invoice.subtotal else Decimal(1)
    groups, bundles = {}, []
    for order_line in order.items.all():
        key = order_line.sku.strip().lower()
        if order_line.bundle_sku and order_line.bundle_sku.strip().lower() in wanted:
            bundles.append(order_line.bundle_sku)
            continue
        if key in wanted and not order_line.bundle_sku:
            groups.setdefault(key, []).append(order_line)
    rows = []
    for key, order_lines in groups.items():
        items, seen = [], set()
        for order_line in order_lines:
            for item in _invoice_items(invoice, order_line):
                if item.pk not in seen:
                    seen.add(item.pk)
                    items.append(item)
        restock = InventoryMovement.objects.filter(order_item__in=order_lines,
            kind__in=["commit", "deficit"]).exists()
        todo = Decimal(wanted[key]) - sum((credited_quantity(item) for item in items), Decimal(0))
        for item in items:
            if todo <= 0:
                break
            take = min(todo, item.quantity - credited_quantity(item))
            if take <= 0:
                continue
            price = (unit_credit(item) * scale).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            rows.append({"item": item, "description": item.description, "quantity": take,
                "unit_price": price, "restock": restock})
            todo -= take
    attention = ""
    if bundles:
        attention = (f"Retur sebagian untuk paket {', '.join(sorted(set(bundles)))}: buat nota kredit dari "
            "invoice secara manual.")
    note = None
    if rows:
        label = PLATFORMS[channel.platform].label
        try:
            with transaction.atomic():
                note = create_credit_note(invoice, lines=rows, issued_on=timezone.localdate(), reason="return",
                    notes=f"Retur sebagian dari {label}, pesanan {data.external_id}",
                    excess_action=CreditNote.EXCESS_PLATFORM)
                OrderStatusEvent.objects.create(order=order, status=order.status,
                    note=f"{label}: {sum(int(r['quantity']) for r in rows)} barang diretur · nota kredit {note.number}")
        except CreditNoteError as error:
            attention = f"Retur sebagian belum tercatat: {error}"
    if attention:
        ChannelOrder.objects.filter(order=order).update(attention=attention[:300])
    return note
