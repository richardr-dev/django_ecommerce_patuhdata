"""Settling a customer return: money and stock in one step.

A return request walks Diminta → Disetujui → Barang diterima → Diperiksa. The inspection records
the condition. Settling it then does everything that follows, in one transaction:

* Retur & refund: a credit note on the order's invoice (issued first when the order has none).
  The note books the sale reversal (Retur penjualan, PPN, Piutang usaha / kas / kredit
  pelanggan). Goods in good condition go back on the shelf and to Persediaan at the cost they
  left at; damaged goods stay out, so their cost remains in HPP as the loss.
* Tukar ukuran/barang: the replacement variant leaves the shelf and, when the returned unit is
  fine, the original comes back. A damaged original is a loss: HPP is booked against Persediaan so
  the books still equal the shelf.

Every stock change is an InventoryMovement with ``source=("credit_note"|"return", id)``."""
import logging
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.accounting.ledger import (
    COGS,
    INVENTORY,
    SAMPLES,
    LedgerError,
    money,
    post_entry,
    register_backlog,
    unposted,
)
from apps.orders.stock import StockError, follow_cost, stock_in, stock_out

from .credit_notes import CreditNoteError, create_credit_note, credited_quantity, paid_per_unit
from .models import CreditNote, Invoice  # views read CreditNote as returns.CreditNote

logger = logging.getLogger(__name__)


class ReturnError(ValueError):
    pass


def _lock(ret):
    from apps.orders.models import ReturnRequest
    return ReturnRequest.objects.select_for_update(of=("self",)).select_related("order", "order_item",
        "order_item__product", "original_variant", "replacement_variant").get(pk=ret.pk)


def return_invoice(ret):
    """The invoice the return is credited against: issued now when the order has none yet."""
    from .services import issue_invoice_for_order
    invoice = Invoice.objects.filter(order=ret.order).exclude(
        status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).first()
    if invoice is None:
        invoice, _ = issue_invoice_for_order(ret.order)
    return invoice


def _invoice_items(invoice, order_line):
    """The invoice lines that sold ``order_line``: same product and, for a size, the same size, so
    a return of size 41 never credits (or restocks) size 42 sold on the same invoice."""
    items = invoice.items.filter(product_id=order_line.product_id)
    if order_line.variant_id:
        same_size = items.filter(variant_id=order_line.variant_id)
        if same_size.exists():
            return same_size
    return items


def returnable_lines(ret):
    """Order lines with the units that can still come back, for the settlement form."""
    rows = []
    invoice = Invoice.objects.filter(order=ret.order).exclude(status=Invoice.STATUS_VOID).first()
    for line in ret.order.items.select_related("product", "variant"):
        credited = 0
        if invoice:
            for item in _invoice_items(invoice, line):
                credited += credited_quantity(item)
        left = max(line.quantity - int(credited), 0)
        suggested = min(left, ret.quantity or left) if (ret.order_item_id == line.pk) else 0
        rows.append({"line": line, "left": left, "suggested": suggested})
    return rows


def units_left(invoice, order_lines):
    """OrderItem id → units of that line not yet credited on ``invoice`` (what a new return can still take)."""
    left = {}
    for line in order_lines:
        credited = sum(credited_quantity(item) for item in _invoice_items(invoice, line))
        left[line.pk] = max(line.quantity - int(credited), 0)
    return left


@transaction.atomic
def settle_refund(ret, *, quantities, issued_on, excess_action="credit", bank_account=None,
        actor=None):
    """``quantities`` maps OrderItem id → units returned. Raises ReturnError."""
    ret = _lock(ret)
    if ret.request_type != "return_refund" or ret.status != "inspected":
        raise ReturnError("Retur ini belum bisa diselesaikan: periksa barangnya dulu.")
    if ret.credit_note_id:
        raise ReturnError("Retur ini sudah diselesaikan.")
    if not ret.condition:
        raise ReturnError("Catat kondisi barang saat pemeriksaan dulu.")
    if excess_action == "refund" and bank_account is None:
        raise ReturnError("Pilih rekening asal uang refund.")
    good = ret.condition == "good"
    invoice = return_invoice(ret)
    lines = []
    for order_line in ret.order.items.select_related("product"):
        quantity = int(quantities.get(order_line.pk, 0) or 0)
        if quantity <= 0:
            continue
        if quantity > order_line.quantity:
            raise ReturnError(f"{order_line.name}: hanya {order_line.quantity} yang dibeli.")
        item = None
        for candidate in _invoice_items(invoice, order_line):
            # A return counts base units (pcs); a line sold per dus counts dus.
            if quantity % candidate.unit_factor == 0 and \
                    candidate.quantity - credited_quantity(candidate) >= quantity // candidate.unit_factor:
                item = candidate
                break
        if item is None:
            raise ReturnError(f"{order_line.name}: tidak ada sisa jumlah di invoice untuk "
                f"dikembalikan {quantity} unit (baris yang dijual per dus hanya bisa diretur per dus utuh; "
                "selebihnya lewat nota kredit).")
        lines.append({"item": item, "quantity": quantity // item.unit_factor, "restock": good,
            "unit_price": paid_per_unit(item)})
    if not lines:
        raise ReturnError("Isi jumlah barang yang dikembalikan.")
    try:
        note = create_credit_note(invoice, lines=lines, issued_on=issued_on, reason="return",
            notes=f"Retur #{ret.pk}", excess_action=excess_action, bank_account=bank_account,
            actor=actor)
    except CreditNoteError as error:
        raise ReturnError(str(error)) from error
    ret.credit_note, ret.status, ret.settled_at = note, "refunded", timezone.now()
    ret.save(update_fields=["credit_note", "status", "settled_at", "updated_at"])
    if not good:
        log_kept_units(note, ret.condition, actor=actor)
    if ret.condition == "promo":
        try:
            post_promo(note, strict=True, actor=actor)
        except LedgerError as error:
            raise ReturnError(str(error)) from error
    return note


KEPT_WORDS = {"damaged": "rusak, tidak masuk stok jual", "promo": "dipakai untuk promosi / sampel"}


def log_kept_units(note, condition, *, actor=None):
    """Goods returned but not put back on the shelf (rusak / promosi) still leave a line in the stock log and the
    stock card (kind ``return_kept``, nothing in or out), so the return can be traced from the item: what came back,
    when, why, and its credit note. The money side is the credit note (and, for promosi, HPP → 6250)."""
    from apps.catalog.models import InventoryLevel
    from apps.orders.inventory import record_movement

    from .credit_notes import _unit_cost
    reason = f"Retur {note.number}: {KEPT_WORDS.get(condition, 'tidak masuk stok')}"
    place = getattr(note.invoice, "warehouse", None)
    for line in note.items.filter(restock=False).exclude(product=None).select_related("invoice_item__variant"):
        units = int(line.quantity * line.unit_factor)
        variant = line.invoice_item.variant if line.invoice_item_id else None
        cost = _unit_cost(note.invoice, line.invoice_item)[0] if line.invoice_item_id else None
        if variant is not None:
            record_movement(store=note.store, kind="return_kept", quantity=units, reason=reason, variant=variant,
                previous_on_hand=variant.stock, new_on_hand=variant.stock, previous_reserved=variant.reserved,
                new_reserved=variant.reserved, actor=actor, source_type="credit_note", source_id=note.pk,
                unit_cost=cost, warehouse=place)
            continue
        levels = InventoryLevel.objects.filter(product_id=line.product_id).select_related("warehouse")
        level = (levels.filter(warehouse=place).first() if place else None) or levels.order_by(
            "warehouse__priority", "warehouse_id").first()
        if level is None:
            continue   # an untracked product: no stock to log against
        record_movement(store=note.store, kind="return_kept", quantity=units, reason=reason, inventory_level=level,
            previous_on_hand=level.on_hand, new_on_hand=level.on_hand, previous_reserved=level.reserved,
            new_reserved=level.reserved, actor=actor, source_type="credit_note", source_id=note.pk, unit_cost=cost)


PROMO_SOURCE = "credit_note_promo"   # the 6250 entry of a return kept for promotion, keyed by its credit note


def promo_cost(note):
    """What the units of ``note`` cost when they were sold: the HPP that moves to promotion."""
    from .credit_notes import _unit_cost
    total = Decimal(0)
    for item in note.items.select_related("invoice_item__product").exclude(invoice_item=None):
        unit, _variant = _unit_cost(note.invoice, item.invoice_item)
        total += unit * item.quantity * item.unit_factor
    return money(total)


def post_promo(note, *, strict=False, actor=None):
    """Returned goods kept for promotion: they stay off the shelf, so their cost is still in the sale's HPP;
    move it to 6250 Sampel & promosi barang (Dr 6250 / Cr 5100). Idempotent."""
    cost = promo_cost(note)
    if cost <= 0:
        return None
    return post_entry(note.store, date=note.issued_on, memo=f"Retur {note.number} dipakai untuk promosi",
        amounts={SAMPLES: cost, COGS: -cost}, source=(PROMO_SOURCE, note.pk), strict=strict, actor=actor)


@register_backlog
def post_unposted_promo_returns(limit=200):
    from apps.orders.models import ReturnRequest
    notes = CreditNote.objects.exclude(status=CreditNote.STATUS_VOID).filter(
        pk__in=ReturnRequest.objects.filter(condition="promo").exclude(credit_note=None).values("credit_note"))
    posted = 0
    for note in list(unposted(notes, PROMO_SOURCE))[:limit]:
        try:
            with transaction.atomic():
                if post_promo(note):
                    posted += 1
        except LedgerError:
            logger.exception("ledger posting failed for promo return %s", note.pk)
    return posted


@transaction.atomic
def settle_exchange(ret, *, replacement_variant, quantity=None, actor=None):
    """Send ``replacement_variant`` in exchange for the returned unit(s)."""
    ret = _lock(ret)
    if ret.request_type != "exchange" or ret.status != "inspected":
        raise ReturnError("Penukaran ini belum bisa dikirim: periksa barangnya dulu.")
    line = ret.order_item
    if line is None:
        raise ReturnError("Penukaran harus menunjuk satu barang di pesanan.")
    if not ret.condition:
        raise ReturnError("Catat kondisi barang saat pemeriksaan dulu.")
    if ret.condition == "promo":
        raise ReturnError("Penukaran tidak bisa dicatat sebagai promosi: pilih layak jual atau rusak.")
    original = ret.original_variant or line.variant
    if replacement_variant is None or replacement_variant.product_id != line.product_id \
            or not replacement_variant.is_active:
        raise ReturnError("Pilih varian pengganti dari produk yang sama.")
    if original and original.pk == replacement_variant.pk:
        raise ReturnError("Varian pengganti harus berbeda dari yang dikembalikan.")
    if original is None:
        raise ReturnError("Barang yang dikembalikan tidak punya varian; penukaran ukuran butuh "
            "varian asal.")
    quantity = int(quantity or line.quantity)
    if not 0 < quantity <= line.quantity:
        raise ReturnError(f"Jumlah penukaran 1 sampai {line.quantity}.")
    cost = line.unit_cost if line.unit_cost is not None else (line.product.cost_price or Decimal(0))
    source = ("return", ret.pk)
    try:
        _send_replacement(ret, line, replacement_variant, quantity, cost, source, actor)
        if ret.condition == "good":
            stock_in(store=ret.order.store, product=line.product, variant=original,
                quantity=quantity, kind="return", actor=actor, source=source, unit_cost=cost,
                reason=f"Barang tukar kembali, retur #{ret.pk}")
            follow_cost(line.product, original, quantity, cost)
        elif cost:
            post_entry(ret.order.store, date=timezone.localdate(), actor=actor,
                source=("return_exchange", ret.pk),
                memo=f"Retur #{ret.pk}: barang rusak, pengganti dikirim",
                amounts={COGS: cost * quantity, INVENTORY: -cost * quantity})
    except (StockError, LedgerError) as error:
        raise ReturnError(str(error)) from error
    ret.replacement_variant, ret.original_variant = replacement_variant, original
    ret.status, ret.settled_at = "replacement_sent", timezone.now()
    ret.save(update_fields=["replacement_variant", "original_variant", "status", "settled_at",
        "updated_at"])
    return ret


def _send_replacement(ret, line, variant, quantity, cost, source, actor):
    """Take the replacement size off the shelf. A size with too few units goes into stok minus for the rest, under
    the same rule as a sale (the company allows it, the person may, a cost is known); otherwise it is refused."""
    from apps.catalog.models import ProductVariant
    from apps.orders.deficits import may_sell_short, sell_variant_short, variant_cost
    store = ret.order.store
    variant = ProductVariant.objects.select_for_update().get(pk=variant.pk)
    short = quantity - variant.available_stock
    if short > 0:
        if not may_sell_short(store, actor):
            raise ReturnError(f"Stok {variant} tinggal {variant.available_stock}. Tambah stok dulu, atau izinkan stok "
                "minus di Stok & Produk › Stok minus.")
        if variant_cost(variant) is None:
            raise ReturnError(f"{variant} belum punya harga pokok, jadi tidak bisa dikirim melebihi stok.")
    taken = quantity - max(short, 0)
    if taken:
        stock_out(store=store, product=line.product, variant=variant, quantity=taken, kind="return", actor=actor,
            source=source, unit_cost=cost, reason=f"Barang pengganti retur #{ret.pk}")
        variant.refresh_from_db()
    if short > 0:
        sell_variant_short(line, variant, short, actor=actor)


def movements(ret):
    """The stock movements this return caused, for the detail page."""
    from django.db.models import Q

    from apps.orders.models import InventoryMovement
    query = Q(source_type="return", source_id=str(ret.pk))
    if ret.credit_note_id:
        query |= Q(source_type="credit_note", source_id=str(ret.credit_note_id))
    return InventoryMovement.objects.filter(query).select_related("variant", "inventory_level__product",
        "inventory_level__warehouse").order_by("created_at")


@transaction.atomic
def record_received_return(order, *, order_item, quantity, reason, reason_detail="", condition,
        issued_on, excess_action="credit", bank_account=None, photo=None, actor=None):
    """A return whose goods are already in the seller's hands (counter, courier back, marketplace
    return received): record it and settle it at once, so the credit note and the stock movement
    happen now instead of after four more clicks. ``quantity`` 0 means every unit still returnable.
    All or nothing: a refusal leaves no return request behind. Raises ReturnError."""
    return record_received_returns(order, rows=[(order_item, quantity)], reason=reason,
        reason_detail=reason_detail, condition=condition, issued_on=issued_on, excess_action=excess_action,
        bank_account=bank_account, photo=photo, actor=actor)[0]


@transaction.atomic
def record_received_returns(order, *, rows, reason, reason_detail="", condition, issued_on,
        excess_action="credit", bank_account=None, photo=None, actor=None):
    """Several items of one sale coming back together: one return request per item (so each shows on
    Retur & penukaran) and **one** credit note for all of them. ``rows`` is [(order_item, quantity)],
    quantity 0 = every unit still returnable. One condition for the whole parcel. All or nothing."""
    from apps.orders.models import ReturnRequest
    if condition not in dict(ReturnRequest.CONDITIONS):
        raise ReturnError("Pilih kondisi barang: layak jual atau rusak.")
    rets, quantities = [], {}
    for order_item, quantity in rows:
        if order_item.pk in quantities:
            continue
        ret = ReturnRequest.objects.create(order=order, order_item=order_item, request_type="return_refund",
            quantity=min(max(int(quantity or 0), 0), order_item.quantity),
            reason=reason if reason in dict(ReturnRequest.REASONS) else "other",
            reason_detail=(reason_detail or "")[:1000], status="inspected", condition=condition,
            photo=photo if not rets else None, original_variant=order_item.variant)
        row = next((r for r in returnable_lines(ret) if r["line"].pk == order_item.pk), None)
        units = row["suggested"] if row else 0
        if units <= 0:
            raise ReturnError(f"{order_item.name}: semua unit sudah diretur atau dikreditkan.")
        quantities[order_item.pk] = units
        rets.append(ret)
    if not rets:
        raise ReturnError("Pilih barang yang dikembalikan.")
    note = settle_refund(rets[0], quantities=quantities, issued_on=issued_on,
        excess_action=excess_action, bank_account=bank_account, actor=actor)
    for ret in rets[1:]:   # the same credit note settles every item of the parcel
        ret.credit_note, ret.status, ret.settled_at = note, "refunded", timezone.now()
        ret.save(update_fields=["credit_note", "status", "settled_at", "updated_at"])
    for ret in rets:
        ret.refresh_from_db()
    return rets


def units_returned(ret):
    """Units of ``ret``'s own item on its credit note (a note may settle several items of one parcel)."""
    if not ret.credit_note_id or ret.order_item is None:
        return None
    invoice_items = {item.pk for item in _invoice_items(ret.credit_note.invoice, ret.order_item)}
    return int(sum(i.quantity * i.unit_factor for i in ret.credit_note.items.all()
        if i.invoice_item_id in invoice_items))


SETTLE_NOW_FROM = ("requested", "approved", "item_received")


@transaction.atomic
def settle_received(ret, *, condition, issued_on, excess_action="credit", bank_account=None, actor=None):
    """An open return request whose goods are already here: skip approve / receive / inspect and settle it
    now (credit note + stock), like a return recorded with "Barang sudah saya terima". No photo needed: the
    seller has the goods. All or nothing. Raises ReturnError."""
    from apps.orders.models import ReturnRequest
    if ret.request_type != "return_refund" or ret.status not in SETTLE_NOW_FROM:
        raise ReturnError("Retur ini tidak bisa diselesaikan langsung.")
    if condition not in dict(ReturnRequest.CONDITIONS):
        raise ReturnError("Pilih kondisi barang: layak jual atau rusak.")
    ret.condition, ret.status = condition, "inspected"
    ret.save(update_fields=["condition", "status", "updated_at"])
    rows = returnable_lines(ret)
    quantities = {r["line"].pk: r["suggested"] for r in rows}
    if not any(quantities.values()):
        raise ReturnError("Semua unit barang ini sudah diretur atau dikreditkan.")
    note = settle_refund(ret, quantities=quantities, issued_on=issued_on, excess_action=excess_action,
        bank_account=bank_account, actor=actor)
    ret.refresh_from_db()
    return note
