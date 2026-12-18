"""Nota kredit: correcting an invoice after it was issued.

Posting (``("credit_note", id)``): the net sale comes off Retur & refund penjualan, the PPN off
PPN keluaran, and the credit goes to Piutang usaha up to what the buyer still owed. What they had
already paid is refunded (bank/cash) or kept as their credit. Goods that come back return to the
shelf and to Persediaan at their cost. Invoices the ledger books through a gateway or marketplace
payment have no receivable, so the whole note is refunded or kept as credit."""
import logging
from decimal import ROUND_DOWN, Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.accounting.ledger import (
    CASH,
    COGS,
    CUSTOMER_CREDIT,
    INVENTORY,
    MARKETPLACE,
    RECEIVABLE,
    REFUNDS,
    VAT,
    LedgerError,
    money,
    post_entry,
    register_backlog,
    reverse_source,
    unposted,
)
from apps.orders.models import OrderItem
from apps.orders.stock import StockError, follow_cost, stock_in, stock_out

from .models import CreditNote, CreditNoteItem, CustomerCredit, Invoice
from .numbering import next_number
from .posting import booked_by_invoice, refresh_status, status_for, sync_invoice

logger = logging.getLogger(__name__)


class CreditNoteError(ValueError):
    pass


def credited_quantity(invoice_item):
    """Units of an invoice line already credited by notes that stand."""
    return invoice_item.credited_lines.exclude(note__status=CreditNote.STATUS_VOID).aggregate(
        total=Sum("quantity", default=0))["total"]


def credited_amount(invoice_item):
    """Amount of an invoice line already credited by notes that stand (before PPN)."""
    return invoice_item.credited_lines.exclude(note__status=CreditNote.STATUS_VOID).aggregate(
        total=Sum("line_total", default=0))["total"]


def line_net(item):
    """What the buyer paid for an invoice line before PPN: its total after its own discount, less its share of the
    invoice discount (spread by value, half up; the last line takes the rest, so the lines add up to subtotal −
    discount exactly). A return credits this, never the price before the invoice discount."""
    invoice = item.invoice
    total = Decimal(item.line_total)
    discount = Decimal(invoice.discount or 0)
    if not discount:
        return total
    items = list(invoice.items.order_by("pk").values_list("pk", "line_total"))
    whole = sum((Decimal(value) for _, value in items), Decimal(0))
    if not whole:
        return total
    shares, given = {}, Decimal(0)
    for index, (pk, value) in enumerate(items):
        share = discount - given if index == len(items) - 1 else money(discount * Decimal(value) / whole)
        shares[pk] = share
        given += share
    return total - shares.get(item.pk, Decimal(0))


def paid_per_unit(item):
    """``line_net`` per unit, rounded down to the cent; the last units of a line take exactly the rest."""
    quantity = Decimal(item.quantity)
    if not quantity:
        return Decimal(0)
    return (line_net(item) / quantity).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def creditable(invoice):
    """Lines of an invoice with what is left to credit on each, and what the buyer paid per unit."""
    rows = []
    for item in invoice.items.select_related("product", "invoice"):
        left = item.quantity - credited_quantity(item)
        if left > 0:
            paid = paid_per_unit(item)
            # the form's boxes hold whole rupiah: rounded down, so a typed note never credits more than was paid
            rows.append({"item": item, "left": left, "paid": paid, "paid_whole": paid.to_integral_value(ROUND_DOWN)})
    return rows


def _unit_cost(invoice, item):
    """What the returned unit cost when it was sold: the order line's cost, else the product's."""
    line = None
    if item.product_id:
        lines = OrderItem.objects.filter(order=invoice.order, product_id=item.product_id)
        if item.variant_id:  # two sizes of one product on the invoice: the size returned
            lines = lines.filter(variant_id=item.variant_id)
        line = lines.first()
    cost = line.unit_cost if line and line.unit_cost is not None else None
    if cost is None and item.product_id:
        cost = item.product.cost_price
    return cost or Decimal(0), (line.variant if line else None)


def _post(note, *, strict=False, actor=None):
    invoice = note.invoice
    booked = booked_by_invoice(invoice)
    direct = note.paid_out if booked else note.total
    if note.excess_action == CreditNote.EXCESS_CREDIT:
        target = CUSTOMER_CREDIT
    elif note.excess_action == CreditNote.EXCESS_PLATFORM:
        target = MARKETPLACE  # the marketplace pays the buyer and takes it off the next payout
    else:
        target = note.bank_account.account.code if note.bank_account_id else CASH
    amounts = {REFUNDS: note.subtotal, VAT: note.tax, RECEIVABLE: -(note.total - direct)}
    amounts[target] = amounts.get(target, Decimal(0)) - direct
    cost = money(sum((item.restocked_cost * item.quantity * item.unit_factor for item in note.items.all()
        if item.restock), Decimal(0)))
    if cost:
        amounts[INVENTORY] = cost
        amounts[COGS] = -cost
    return post_entry(note.store, date=note.issued_on, strict=strict, actor=actor,
        source=("credit_note", note.pk),
        memo=f"Nota kredit {note.number} · invoice {invoice.number}", amounts=amounts)


@transaction.atomic
def create_credit_note(invoice, *, lines, issued_on, reason="return", notes="",
        excess_action=CreditNote.EXCESS_CREDIT, bank_account=None, warehouse=None, actor=None, tax=None, gross=None):
    """``lines`` is ``[{"item": InvoiceItem or None, "description", "quantity", "unit_price",
    "restock": bool}]``. Raises CreditNoteError when the note is not allowed. Restocked units go to
    ``warehouse`` (the store's default when not given, e.g. a register refund names its own outlet).
    ``tax`` fixes the note's PPN (never above what is left on the invoice): an amount agreed with PPN in it, such as
    a settlement discount, whose whole-rupiah DPP + rounded-down PPN cannot reach it exactly. ``gross`` is what the
    buyer paid with PPN for these units (a register's receipt in whole rupiah): the PPN takes the cents, so the note,
    and the cash a drawer hands back, is that amount exactly instead of DPP rounded down + PPN rounded down."""
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status in {Invoice.STATUS_DRAFT, Invoice.STATUS_VOID}:
        raise CreditNoteError("Invoice ini tidak bisa dibuatkan nota kredit.")
    if invoice.order.order_type == "opening":
        # No sale or PPN of it is in these books to reverse: an amount the buyer will not pay is
        # written off ("Hapus piutang"), a wrong amount is voided and entered again.
        raise CreditNoteError("Invoice saldo awal tidak memakai nota kredit. Hapus piutangnya, atau batalkan "
            "dan catat ulang bila jumlahnya salah.")
    if bank_account and bank_account.store_id != invoice.store_id:
        raise CreditNoteError("Rekening tidak ditemukan.")
    if excess_action == CreditNote.EXCESS_PLATFORM and \
            invoice.order.channel not in CreditNote.MARKETPLACE_CHANNELS:
        raise CreditNoteError("Potongan pencairan hanya untuk pesanan marketplace.")
    rows, subtotal = [], Decimal(0)
    for line in lines:
        quantity, price = Decimal(line["quantity"]), money(line["unit_price"])
        if quantity <= 0 or price < 0:
            continue
        item = line.get("item")
        if item is not None:
            if item.invoice_id != invoice.pk:
                raise CreditNoteError("Baris bukan milik invoice ini.")
            left = item.quantity - credited_quantity(item)
            if quantity > left:
                raise CreditNoteError(f"{item.description}: hanya {left:g} yang masih bisa "
                    "dikreditkan.")
            units = quantity * item.unit_factor
            if line.get("restock") and item.product_id and units != units.to_integral_value():
                raise CreditNoteError(f"{item.description}: barang yang kembali harus utuh dalam satuan dasar "
                    f"({quantity:g} {item.unit or ''} = {units:g}).")
        total = money(quantity * price)
        if item is not None and quantity == left:
            # The last units of a line credited at what the buyer paid per unit: that unit price is rounded down to
            # the cent (100.000 for 3 → 33.333,33), so the note would credit 99.999,99 and leave Rp0,01 owed forever.
            # They take exactly what is left of the line; a price deliberately different is kept as typed.
            # (A form shows whole rupiah, so a price within Rp1 a unit of what is left counts as "the rest".)
            rest = money(line_net(item) - credited_amount(item))
            if rest >= 0 and abs(rest - total) <= quantity:
                total = rest
        subtotal += total
        rows.append({**line, "quantity": quantity, "unit_price": price, "line_total": total})
    if not rows or subtotal <= 0:
        raise CreditNoteError("Isi minimal satu baris dengan jumlah lebih dari nol.")
    from .services import vat_amount
    # PPN rounded down like the invoice's, never more than is left of it; the note that credits the last of every line
    # takes exactly the rest, so returns in parts never leave Rp1 of PPN owed.
    fixed = tax
    tax = vat_amount(subtotal, invoice.tax_rate) if invoice.tax_rate and invoice.tax else Decimal(0)
    if fixed is not None:
        tax = money(fixed) if invoice.tax else Decimal(0)
    if tax or invoice.tax:
        earlier = invoice.credit_notes.exclude(status=CreditNote.STATUS_VOID).aggregate(
            total=Sum("tax", default=0))["total"]
        left = max(invoice.tax - earlier, Decimal(0))
        now = {row["item"].pk: row["quantity"] for row in rows if row.get("item") is not None}
        finished = invoice.items.exists() and all(
            item.quantity - credited_quantity(item) - now.get(item.pk, 0) <= 0 for item in invoice.items.all())
        tax = left if finished and fixed is None else min(tax, left)
        if gross is not None and fixed is None and not finished:
            wanted = min(max(money(gross) - subtotal, Decimal(0)), left)
            if abs(wanted - tax) <= sum(row["quantity"] for row in rows):     # cents of rounding, never more
                tax = wanted
    total = subtotal + tax
    already = invoice.credit_notes.exclude(status=CreditNote.STATUS_VOID).aggregate(
        total=Sum("total", default=0))["total"]
    rounding = Decimal(invoice.rounding or 0)
    if rounding and fixed is None:
        # An invoice whose total was rounded (a register's Rp100 / Rp500 rounding, the cents of a PPN-inclusive price)
        # asked the buyer other than its lines: the note that credits the last of every line credits what was paid.
        # Rounded down, always (before, a full return of such a receipt was refused as more than the invoice);
        # rounded up, for a register's receipt (``gross``), so the drawer hands back what it took. The rounding stays
        # in 4950 and the part of the line credited more or less in Penjualan, so the two cancel.
        now = {row["item"].pk: row["quantity"] for row in rows if row.get("item") is not None}
        finished = invoice.items.exists() and all(
            item.quantity - credited_quantity(item) - now.get(item.pk, 0) <= 0 for item in invoice.items.all())
        gap = invoice.total - already - total          # > 0: the note would credit less than is left
        if finished and ((gap < 0 and -gap <= -rounding) or (gap > 0 and gross is not None and gap <= rounding)):
            for row in reversed(rows):
                take = max(gap, -row["line_total"])
                row["line_total"] += take
                subtotal, total, gap = subtotal + take, total + take, gap - take
                if not gap:
                    break
    if already + total > invoice.total:
        raise CreditNoteError(f"Total nota kredit (Rp{already + total:,.0f}) melebihi nilai "
            f"invoice (Rp{invoice.total:,.0f}).".replace(",", "."))
    booked = booked_by_invoice(invoice)
    if booked:
        sync_invoice(invoice, actor=actor)  # an invoice older than ledger posting
        owed = invoice.amount_due
        applied = min(total, owed)
    else:
        applied = Decimal(0)
    paid_out = total - applied
    note = CreditNote.objects.create(store=invoice.store, invoice=invoice,
        number=next_number(invoice.store, "CN", issued_on), issued_on=issued_on, reason=reason,
        notes=notes[:500], buyer_name=invoice.buyer_name, buyer_npwp=invoice.buyer_npwp,
        subtotal=subtotal, tax_rate=invoice.tax_rate, tax=tax, total=total, applied=applied,
        paid_out=paid_out, excess_action=excess_action, bank_account=bank_account,
        created_by=actor)
    for row in rows:
        item = row.get("item")
        cost, variant = (_unit_cost(invoice, item) if item is not None else (Decimal(0), None))
        restock = bool(row.get("restock") and item is not None and item.product_id)
        CreditNoteItem.objects.create(note=note, invoice_item=item,
            product=item.product if item else None, variant=variant if restock else None,
            description=row.get("description") or (item.description if item else "Koreksi"),
            sku=item.sku if item else "", quantity=row["quantity"], unit_price=row["unit_price"],
            line_total=row["line_total"], restock=restock, restocked_cost=cost if restock else 0,
            unit_factor=item.unit_factor if item is not None else 1)
    try:
        _post(note, strict=True, actor=actor)
        from apps.orders.lots import receiving
        for line in note.items.filter(restock=True).select_related("product", "variant", "invoice_item__lot"):
            lot = line.invoice_item.lot if line.invoice_item_id else None   # a lot chosen on the sale takes it back
            with receiving(lot.code if lot else "", returning=True):
                stock_in(store=invoice.store, product=line.product, variant=line.variant,
                    quantity=int(line.quantity * line.unit_factor), kind="return", actor=actor,
                    reason=f"Retur dari nota kredit {note.number}", warehouse=warehouse,
                    source=("credit_note", note.pk), unit_cost=line.restocked_cost)
            follow_cost(line.product, line.variant, int(line.quantity * line.unit_factor), line.restocked_cost)
    except (LedgerError, StockError) as error:
        raise CreditNoteError(str(error)) from error
    if paid_out and excess_action == CreditNote.EXCESS_CREDIT:
        CustomerCredit.objects.create(store=invoice.store, customer=invoice.order.customer,
            buyer_name=invoice.buyer_name, kind="credit_note", date=issued_on, amount=paid_out,
            note=f"Nota kredit {note.number}", invoice=invoice, credit_note=note, created_by=actor)
    refresh_status(invoice)
    return note


@transaction.atomic
def void_credit_note(note, *, actor=None, reason=None):
    """Void a note: stock it put back leaves again, its entries are reversed. ``reason`` is required when a person
    voids it from its page (``None`` = an automatic void by an import or a marketplace return)."""
    note = CreditNote.objects.select_for_update().get(pk=note.pk)
    if note.status == CreditNote.STATUS_VOID:
        return note
    if reason is not None and len(reason.strip()) < 5:
        raise CreditNoteError("Tulis alasan pembatalan nota kredit (minimal 5 huruf).")
    try:
        for line in note.items.filter(restock=True).select_related("product", "variant"):
            stock_out(store=note.store, product=line.product, variant=line.variant,
                quantity=int(line.quantity * line.unit_factor), kind="adjust", actor=actor,
                reason=f"Pembatalan nota kredit {note.number}",
                source=("credit_note", note.pk), unit_cost=line.restocked_cost)
            follow_cost(line.product, line.variant, -int(line.quantity * line.unit_factor), line.restocked_cost)
        reverse_source(note.store, "credit_note", note.pk, actor=actor, strict=True,
            memo=f"Pembatalan nota kredit {note.number}")
        reverse_source(note.store, "credit_note_promo", note.pk, actor=actor, strict=True,
            memo=f"Pembatalan promosi nota kredit {note.number}")   # a return kept for promotion
    except (LedgerError, StockError) as error:
        raise CreditNoteError(str(error)) from error
    note.status = CreditNote.STATUS_VOID
    note.voided_at, note.voided_by, note.void_reason = timezone.now(), actor, (reason or "").strip()[:300]
    note.save(update_fields=["status", "voided_at", "voided_by", "void_reason"])
    CustomerCredit.objects.filter(credit_note=note).update(voided=True)
    refresh_status_after_void(note.invoice)
    return note


def refresh_status_after_void(invoice):
    """A voided note no longer counts: the invoice may be open again."""
    if invoice.status != Invoice.STATUS_VOID:
        invoice.status = status_for(invoice)
        invoice.save(update_fields=["status"])


@register_backlog
def post_unposted_credit_notes(limit=200):
    posted = 0
    notes = CreditNote.objects.exclude(status=CreditNote.STATUS_VOID).select_related(
        "store", "invoice__order", "bank_account__account")[:limit]
    for note in unposted(notes, "credit_note"):
        try:
            with transaction.atomic():
                _post(note)
            posted += 1
        except LedgerError:
            logger.exception("ledger posting failed for credit note %s", note.pk)
    return posted
