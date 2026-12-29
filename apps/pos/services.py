"""Kasir (POS): registers, shifts and receipts. See docs/pos-architecture.md.

The register never writes the ledger itself. A receipt is ``create_sales_invoice(channel="pos",
warehouse=outlet)`` (stock off that outlet's shelf, HPP, the invoice entry) plus one invoice payment per
tender: cash into the register's own cash account, card and QRIS into Piutang EDC / QRIS (1210), a
transfer into the bank account named. What the drawer should hold is therefore simply the ledger
balance of the register's cash account, and closing a shift compares that with the count."""
import secrets
from collections import defaultdict
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Count, Sum
from django.utils import timezone

from apps.accounting import approvals, bank
from apps.accounting.ledger import (
    CASH_OVER,
    CASH_SHORT,
    LedgerError,
    post_entry,
    post_expense,
    register_backlog,
    unposted,
)
from apps.accounting.models import EXPENSE_CATEGORIES, CashTransaction, Expense
from apps.catalog.models import PriceList
from apps.orders.models import Order, OrderStatusEvent
from apps.orders.wholesale import form_tiers, quantity_prices
from apps.shops import customer_match, permissions
from apps.shops.audit import log as audit_log
from apps.shops.models import Customer
from apps.tax.credit_notes import (
    CreditNoteError,
    create_credit_note,
    credited_quantity,
    paid_per_unit,
)
from apps.tax.models import CreditNote, InvoiceExchange, InvoicePayment
from apps.tax.posting import void_invoice
from apps.tax.pricing import list_price
from apps.tax.sales import create_sales_invoice, line_net, price_lines
from apps.tax.services import InvoiceError, exclusive_price, record_payment, tax_profile

from .models import PosOutletSettings, PosRegister, PosSale, PosShift, PosTender

ZERO = Decimal(0)
WALK_IN = "Pelanggan umum"
PAYMENT_METHOD = {PosTender.CASH: InvoicePayment.METHOD_CASH, PosTender.QRIS: InvoicePayment.METHOD_QRIS_POS,
    PosTender.EDC: InvoicePayment.METHOD_EDC, PosTender.TRANSFER: InvoicePayment.METHOD_TRANSFER}


class PosError(ValueError):
    pass


def rp(value):
    return "Rp" + f"{Decimal(value):,.0f}".replace(",", ".")


def _money(value):
    try:
        return Decimal(str(value or 0)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    except ArithmeticError as exc:
        raise PosError("Jumlah tidak dikenali.") from exc


# ---------------------------------------------------------------------------
# Registers
# ---------------------------------------------------------------------------

def settings_for(outlet):
    return PosOutletSettings.objects.get_or_create(outlet=outlet)[0]


def update_settings(outlet, *, prices_include_tax, rounding_step, max_discount_pct, receipt_header="",
        receipt_footer="", customer_prices=False, receipt_layout=None, actor=None):
    """How an outlet sells: PPN-inclusive shelf prices, cash rounding, the cashier's discount limit and
    the text on its receipts."""
    try:
        rounding_step, limit = int(rounding_step or 0), Decimal(str(max_discount_pct or 0))
    except (ValueError, ArithmeticError) as exc:
        raise PosError("Angka pengaturan tidak dikenali.") from exc
    if rounding_step not in dict(PosOutletSettings.ROUNDING):
        raise PosError("Pilih pembulatan yang tersedia.")
    if not 0 <= limit <= 100:
        raise PosError("Batas diskon kasir antara 0 dan 100 persen.")
    config = settings_for(outlet)
    config.prices_include_tax, config.rounding_step, config.max_discount_pct = bool(prices_include_tax), rounding_step, limit
    config.receipt_header, config.receipt_footer = (receipt_header or "").strip()[:200], (receipt_footer or "").strip()[:200]
    config.customer_prices = bool(customer_prices)
    config.receipt_layout = outlet.store.print_layouts.filter(kind="receipt", pk=receipt_layout).first() \
        if str(receipt_layout or "").isdigit() else None
    config.save()
    audit_log(outlet.store, actor, "pos.settings_changed", config, outlet=outlet.name, pembulatan=rounding_step,
        batas_diskon=limit, harga_termasuk_ppn=config.prices_include_tax,
        daftar_harga_pelanggan=config.customer_prices)
    return config


@transaction.atomic
def create_register(store, *, outlet, code, name="", actor=None):
    """A new cash drawer in ``outlet``, with its own cash account ("Kas kasir <outlet> <code>")."""
    code = (code or "").strip().upper()[:8]
    if not code:
        raise PosError("Kode register wajib diisi, misalnya K1.")
    if outlet is None or outlet.store_id != store.id or not outlet.is_active:
        raise PosError("Pilih outlet aktif milik perusahaan ini.")
    if not outlet.is_outlet:
        raise PosError(f"{outlet.name} adalah gudang, bukan outlet. Tandai sebagai outlet lebih dulu.")
    if PosRegister.objects.filter(store=store, code__iexact=code).exists():
        raise PosError(f"Register {code} sudah ada.")
    try:
        cash = bank.add_bank_account(store, name=f"Kas kasir {outlet.name} {code}", kind="cash")
    except bank.BankError as exc:
        raise PosError(str(exc)) from exc
    register = PosRegister.objects.create(store=store, outlet=outlet, code=code,
        name=(name or "").strip()[:80] or f"Kasir {code}", cash_account=cash)
    settings_for(outlet)
    audit_log(store, actor, "pos.register_created", register, outlet=outlet.name, code=code)
    return register


def registers_for(store, user):
    """The active registers ``user`` may serve: every outlet for back-office roles, only the pinned
    outlet for a member with ``StoreStaff.outlet`` set (a cashier)."""
    registers = PosRegister.objects.filter(store=store, is_active=True).select_related("outlet", "cash_account")
    member = store.staff_members.filter(user=user).first()
    if member and member.outlet_id:
        registers = registers.filter(outlet_id=member.outlet_id)
    from apps.shops import sites
    return sites.scope(registers, user, store, "outlet")   # a person limited to some locations: theirs only


def drawer_balance(register):
    """What the books say is in the drawer now."""
    return bank.balances(register.store, [register.cash_account])[register.cash_account.id]


def open_shift_of(register, *, lock=False):
    shifts = PosShift.objects.filter(register=register, status=PosShift.OPEN)
    return (shifts.select_for_update() if lock else shifts).first()


# ---------------------------------------------------------------------------
# Shifts
# ---------------------------------------------------------------------------

def _transfer(store, source, target, amount, text, actor):
    try:
        return bank.record_cash_transaction(store, kind=CashTransaction.TRANSFER, bank_account=source,
            to_bank_account=target, amount=amount, date=timezone.localdate(), description=text, actor=actor)
    except (bank.BankError, LedgerError) as exc:
        raise PosError(str(exc)) from exc


@transaction.atomic
def open_shift(register, *, opening_float, actor, fund_from=None):
    """Start a shift with the counted float. The count must agree with the books: a difference is
    moved from (or back to) ``fund_from``, the account the float money comes from, and refused when
    none is named, so a drawer never starts with money nobody can explain."""
    register = PosRegister.objects.select_for_update().get(pk=register.pk)
    if not register.is_active:
        raise PosError("Register ini tidak aktif.")
    if open_shift_of(register):
        raise PosError(f"{register.name} masih punya shift yang terbuka. Tutup shift itu lebih dulu.")
    opening_float = _money(opening_float)
    if opening_float < 0:
        raise PosError("Modal kasir tidak boleh negatif.")
    difference = opening_float - drawer_balance(register)
    if difference:
        if fund_from is None:
            raise PosError(f"Menurut buku laci berisi {rp(opening_float - difference)}, Anda menghitung "
                f"{rp(opening_float)}. Pilih rekening asal modal kasir, atau hitung ulang.")
        if fund_from.pk == register.cash_account_id or fund_from.store_id != register.store_id:
            raise PosError("Pilih rekening lain sebagai asal modal kasir.")
        if difference > 0:
            _transfer(register.store, fund_from, register.cash_account, difference,
                f"Modal kasir {register.name}", actor)
        else:
            _transfer(register.store, register.cash_account, fund_from, -difference,
                f"Kelebihan laci {register.name} disetor", actor)
    shift = PosShift.objects.create(register=register, opened_by=actor, opening_float=opening_float)
    audit_log(register.store, actor, "pos.shift_opened", shift, register=register.code, modal=opening_float)
    return shift


def post_shift_variance(shift, *, strict=False, actor=None):
    """Book the drawer's shortage (6980) or surplus (7250) found at the close. Idempotent."""
    if not shift.variance:
        return None
    register = shift.register
    other = CASH_SHORT if shift.variance < 0 else CASH_OVER
    return post_entry(register.store, date=shift.closed_on or timezone.localdate(), strict=strict, actor=actor,
        cost_center=register.outlet.cost_center, source=("pos_shift", shift.pk),
        memo=f"Selisih kas tutup shift {register.outlet.name} {register.code}",
        amounts={register.cash_account.account.code: shift.variance, other: -shift.variance})


@transaction.atomic
def close_shift(shift, *, counted_cash, actor, deposit_to=None, keep_float=0, note=""):
    """Close with the counted cash. The difference from the books is posted as a shortage or surplus,
    then everything above ``keep_float`` (tomorrow's float) goes to ``deposit_to`` when given."""
    shift = PosShift.objects.select_for_update().select_related("register__outlet", "register__cash_account__account",
        "register__store").get(pk=shift.pk)
    if not shift.is_open:
        raise PosError("Shift ini sudah ditutup.")
    register, today = shift.register, timezone.localdate()
    counted, keep_float = _money(counted_cash), _money(keep_float)
    if counted < 0 or keep_float < 0:
        raise PosError("Jumlah tidak boleh negatif.")
    if keep_float > counted:
        raise PosError("Modal yang ditinggal melebihi uang yang dihitung.")
    expected = drawer_balance(register)
    shift.expected_cash, shift.counted_cash, shift.variance = expected, counted, counted - expected
    shift.status, shift.closed_by, shift.closed_at, shift.closed_on = PosShift.CLOSED, actor, timezone.now(), today
    shift.note = (note or "").strip()[:300]
    deposit = counted - keep_float if deposit_to is not None else ZERO
    shift.deposited = deposit
    if shift.variance and approvals.required(register.store, "pos_shift_variance", abs(shift.variance), actor):
        shift.variance_pending_approval = True
        shift.save()
        shift.variance_request = approvals.submit(register.store, "pos_shift_variance", abs(shift.variance),
            summary=f"Selisih kas {rp(abs(shift.variance))} tutup shift {register.outlet.name} {register.code}",
            payload={"shift_id": shift.pk}, requester=actor, subject=shift)
        shift.save(update_fields=["variance_request"])
    else:
        shift.save()
        try:
            post_shift_variance(shift, strict=True, actor=actor)
        except LedgerError as exc:
            raise PosError(str(exc)) from exc
    if deposit > 0:
        if deposit_to.pk == register.cash_account_id or deposit_to.store_id != register.store_id:
            raise PosError("Pilih rekening lain sebagai tujuan setoran.")
        _transfer(register.store, register.cash_account, deposit_to, deposit,
            f"Setoran kas {register.name}", actor)
    audit_log(register.store, actor, "pos.shift_closed", shift, register=register.code, dihitung=counted,
        menurut_buku=expected, selisih=shift.variance, disetor=deposit,
        menunggu_persetujuan=shift.variance_pending_approval)
    return shift


@register_backlog
def post_unposted_shift_variances():
    posted = 0
    shifts = PosShift.objects.filter(status=PosShift.CLOSED, variance_pending_approval=False).exclude(variance=0)
    for shift in unposted(shifts, "pos_shift"):
        post_shift_variance(shift)
        posted += 1
    return posted


# ---------------------------------------------------------------------------
# Paid-in / paid-out: cash moved to or from the open drawer outside a sale
# ---------------------------------------------------------------------------

def record_paid_out(shift, *, amount, reason, category="6900", actor):
    """Petty cash out of the till (parking, ice, a small errand): an ordinary ``Expense`` paid from
    the register's cash account, posted immediately like any other expense."""
    shift = PosShift.objects.select_related("register__store", "register__outlet", "register__cash_account"
        ).get(pk=shift.pk)
    if not shift.is_open:
        raise PosError("Shift ini sudah ditutup.")
    register = shift.register
    if not permissions.can(actor, register.store, "pos.shift"):
        raise PosError("Anda tidak berhak mencatat kas keluar kasir.")
    amount = _money(amount)
    if amount <= 0:
        raise PosError("Jumlah harus lebih dari nol.")
    if category not in dict(EXPENSE_CATEGORIES):
        category = "6900"
    reason = (reason or "").strip()[:200] or "Kas keluar kasir"
    expense = Expense.objects.create(store=register.store, date=timezone.localdate(), category=category,
        description=reason, amount=amount, bank_account=register.cash_account,
        cost_center=register.outlet.cost_center, created_by=actor)
    try:
        post_expense(expense)
    except LedgerError as exc:
        expense.delete()
        raise PosError(str(exc)) from exc
    audit_log(register.store, actor, "pos.paid_out", shift, register=register.code, jumlah=amount, alasan=reason)
    return expense


def record_paid_in(shift, *, amount, fund_from, reason, actor):
    """A manager tops up the float mid-shift: a bank transfer from ``fund_from`` into the
    register's cash account, exactly like the float at shift open."""
    shift = PosShift.objects.select_related("register__store", "register__cash_account").get(pk=shift.pk)
    if not shift.is_open:
        raise PosError("Shift ini sudah ditutup.")
    register = shift.register
    if not permissions.can(actor, register.store, "pos.refund"):
        raise PosError("Hanya manajer yang bisa menambah modal kasir saat shift berjalan.")
    amount = _money(amount)
    if amount <= 0:
        raise PosError("Jumlah harus lebih dari nol.")
    if fund_from is None or fund_from.pk == register.cash_account_id or fund_from.store_id != register.store_id:
        raise PosError("Pilih rekening asal kas masuk.")
    reason = (reason or "").strip()[:200] or "Kas masuk kasir"
    transaction_row = _transfer(register.store, fund_from, register.cash_account, amount, reason, actor)
    audit_log(register.store, actor, "pos.paid_in", shift, register=register.code, jumlah=amount, alasan=reason)
    return transaction_row


# ---------------------------------------------------------------------------
# Void and refund: undoing a receipt
# ---------------------------------------------------------------------------

@transaction.atomic
def void_sale(sale, *, actor, reason=""):
    """Cancel a receipt while its shift is still open: the invoice reverses (stock back on the
    outlet's shelf, the entry and its tender reversed). A cashier may only void their own receipt;
    a manager or admin (``pos.refund``) may void anyone's. After the shift closes a mistake is a
    refund, never a void (decision 6, ``docs/pos-architecture.md``)."""
    sale = PosSale.objects.select_for_update().select_related("register__store", "shift", "invoice").get(pk=sale.pk)
    store = sale.register.store
    if sale.status == PosSale.VOID:
        raise PosError("Struk ini sudah dibatalkan.")
    if not permissions.can(actor, store, "pos.void"):
        raise PosError("Anda tidak berhak membatalkan struk.")
    if not sale.shift.is_open:
        raise PosError("Shift struk ini sudah ditutup. Gunakan retur/refund untuk membatalkannya.")
    if sale.cashier_id != actor.id and not permissions.can(actor, store, "pos.refund"):
        raise PosError("Anda hanya bisa membatalkan struk Anda sendiri. Minta manajer untuk struk lain.")
    if sale.exchanged_from_id or sale.invoice.exchanges_out.exists():
        raise PosError("Struk ini bagian dari tukar barang dan tidak bisa dibatalkan. Gunakan retur/refund.")
    try:
        void_invoice(sale.invoice, actor=actor)
    except LedgerError as exc:
        raise PosError(str(exc)) from exc
    sale.status, sale.voided_by, sale.voided_at = PosSale.VOID, actor, timezone.now()
    sale.void_reason = (reason or "").strip()[:300]
    sale.save(update_fields=["status", "voided_by", "voided_at", "void_reason"])
    audit_log(store, actor, "pos.sale_voided", sale.shift, struk=sale.number, alasan=sale.void_reason)
    return sale


@transaction.atomic
def refund_sale(sale, *, actor, lines, reason=""):
    """Return goods from a paid receipt and refund the register's drawer. ``lines`` is
    ``[{"item": InvoiceItem pk, "quantity", "restock": bool}]``. Good goods go back to the
    outlet's own shelf (``create_credit_note(warehouse=)``), a size to that size's row there; damaged ones
    stay out. Each unit is credited at what the buyer paid for it (``paid_per_unit``: after the line's and its
    share of the receipt's discount)."""
    sale = PosSale.objects.select_related("register__store", "register__outlet", "invoice").get(pk=sale.pk)
    store = sale.register.store
    if not permissions.can(actor, store, "pos.refund"):
        raise PosError("Anda tidak berhak melakukan retur/refund di kasir.")
    if sale.status != PosSale.PAID:
        raise PosError("Struk ini sudah dibatalkan.")
    items = {item.pk: item for item in sale.invoice.items.all()}
    rows = []
    for line in lines:
        item = items.get(int(line.get("item") or 0))
        if item is None:
            raise PosError("Baris retur tidak ditemukan pada struk ini.")
        rows.append({"item": item, "description": item.description, "quantity": line.get("quantity"),
            "unit_price": paid_per_unit(item), "restock": bool(line.get("restock", True))})
    gross = _gross_paid(sale, rows)
    register = sale.register
    try:
        with transaction.atomic():
            cash = drawer_balance(register)
            note = create_credit_note(sale.invoice, lines=rows, issued_on=timezone.localdate(), reason="pos_refund",
                notes=(reason or "")[:500], excess_action=CreditNote.EXCESS_REFUND,
                bank_account=register.cash_account, warehouse=register.outlet, actor=actor, gross=gross)
            if note.paid_out > cash:          # the drawer cannot hand out money it does not hold
                raise PosError(f"Uang di laci kasir {register.code} tinggal {rp(cash)}, kurang untuk refund "
                    f"{rp(note.paid_out)}. Catat kas masuk ke laci lebih dulu.")
    except CreditNoteError as exc:
        raise PosError(str(exc)) from exc
    audit_log(store, actor, "pos.refund", sale.shift, struk=sale.number, nota=note.number, total=note.total)
    return note


def _cart_price(sale, item):
    """The shelf price per unit of a receipt line, as the receipt printed it."""
    items = list(sale.invoice.items.order_by("pk").values_list("pk", flat=True))
    cart = sale.cart or []
    index = items.index(item.pk) if item.pk in items else -1
    return _money(cart[index].get("price")) if 0 <= index < len(cart) else None


def _gross_paid(sale, rows):
    """What the buyer paid in whole rupiah for the units in ``rows`` (``item``, ``quantity``), or None when a line
    is not on the receipt's cart (an older receipt)."""
    total = ZERO
    for row in rows:
        try:
            paid = _shelf_paid(sale, row["item"], Decimal(str(row["quantity"] or 0)))
        except ArithmeticError:
            return None
        if paid is None:
            return None
        total += paid.quantize(Decimal(1), ROUND_HALF_UP)
    return total


def _shelf_paid(sale, item, quantity):
    """What the buyer paid at the shelf (PPN included) for ``quantity`` units of a receipt line: the line's
    total on the receipt less its share of the receipt discount. The receipt's cart lists its lines in the
    order of the invoice's lines."""
    items = list(sale.invoice.items.order_by("pk").values_list("pk", flat=True))
    cart = sale.cart or []
    index = items.index(item.pk) if item.pk in items else -1
    if index < 0 or index >= len(cart):
        return None
    line = cart[index]
    totals = [_money(row.get("total")) for row in cart]
    whole = sum(totals, ZERO)
    total = totals[index] - (_money(sale.discount) * totals[index] / whole if whole else ZERO)
    qty = Decimal(str(line.get("qty") or 0))
    return (total * Decimal(quantity) / qty) if qty else None


@transaction.atomic
def exchange_sale(sale, *, actor, item, quantity, replacement_code, condition="good", tenders=(), reason="",
        idem_key=""):
    """Swap goods from a paid receipt at the register (another size, another item), in the register's open
    shift. The original receipt stays as issued: a credit note takes the units back (good ones to this
    outlet's shelf, at what the buyer paid), and a new receipt sells the replacement at its shelf price, paid
    first from that credit. A dearer replacement takes the difference in ``tenders`` (like a sale); a cheaper
    one hands the rest back from the drawer. Both receipts and the credit note are tied by an
    ``InvoiceExchange``, so the invoice pages show the swap. Returns the new ``PosSale``."""
    from apps.tax.exchanges import ExchangeError, find_replacement
    from apps.tax.receipts import ReceiptError, apply_credit, refund_credit

    store, idem_key = sale.store, (idem_key or "").strip()[:64]
    if idem_key:
        earlier = PosSale.objects.filter(store=store, idem_key=idem_key).first()
        if earlier:
            return earlier
    sale = PosSale.objects.select_for_update(of=("self",)).select_related(
        "register__outlet", "register__cash_account", "invoice", "customer").get(pk=sale.pk)
    register, invoice = sale.register, sale.invoice
    if not permissions.can(actor, store, "pos.refund"):
        raise PosError("Anda tidak berhak melakukan tukar barang di kasir. Minta manajer.")
    if sale.status != PosSale.PAID:
        raise PosError("Struk ini sudah dibatalkan.")
    shift = open_shift_of(register, lock=True)
    if shift is None:
        raise PosError(f"Buka shift kasir {register.code} lebih dulu: selisih harga masuk atau keluar dari lacinya.")
    item = invoice.items.filter(pk=getattr(item, "pk", item)).select_related("product", "variant").first()
    if item is None or item.product_id is None:
        raise PosError("Pilih barang yang ditukar dari struk ini.")
    try:
        quantity = Decimal(str(quantity))
    except ArithmeticError:
        raise PosError("Jumlah tidak terbaca.") from None
    left = item.quantity - credited_quantity(item)
    if quantity <= 0 or quantity != quantity.to_integral_value() or quantity > left:
        raise PosError(f"Jumlah yang bisa ditukar 1 sampai {left:g}.")
    if condition not in dict(InvoiceExchange.CONDITIONS):
        raise PosError("Pilih kondisi barang yang kembali.")
    try:
        product, variant = find_replacement(store, replacement_code)
    except ExchangeError as error:
        raise PosError(str(error)) from error
    if product.pk == item.product_id and (variant.pk if variant else None) == item.variant_id:
        raise PosError("Barang pengganti sama dengan barang yang ditukar.")
    outlet, today = register.outlet, timezone.localdate()
    paid = _shelf_paid(sale, item, quantity)
    price_list = sale_price_list(sale)
    bought = defaultdict(int)          # a size swapped later keeps the harga grosir of the quantity on its receipt
    for sold in invoice.items.all():
        bought[sold.product_id] += int(sold.quantity)
    cart = _clean_cart(store, [{"product": product, "variant": variant, "qty": quantity}], price_list, bought)
    original_price = _cart_price(sale, item)
    if product.pk == item.product_id and paid is not None and original_price == cart[0]["unit_price"]:
        # Another size of the same article at the same shelf price keeps the discount the buyer had on it: a size
        # swap costs nothing, as at any shop counter. Another article is priced at its shelf price.
        carried = (cart[0]["qty"] * cart[0]["unit_price"] - paid).quantize(Decimal(1), ROUND_HALF_UP)
        if carried > 0:
            cart = _clean_cart(store, [{"product": product, "variant": variant, "qty": quantity,
                "discount": carried}], price_list, bought)
    figures = quote(store, outlet, cart)
    try:
        note = create_credit_note(invoice, lines=[{"item": item, "quantity": quantity,
                "unit_price": paid_per_unit(item), "restock": condition == "good"}],
            gross=paid.quantize(Decimal(1), ROUND_HALF_UP) if paid is not None else None,
            issued_on=today, reason="return", excess_action=CreditNote.EXCESS_CREDIT, warehouse=outlet,
            actor=actor, notes=f"Tukar barang di kasir: {item.sku or item.description} ditukar dengan "
                f"{cart[0]['sku']} (struk {sale.number})")
    except CreditNoteError as error:
        raise PosError(str(error)) from error
    credit = note.total
    # The difference is judged at the shelf, as the buyer sees it: the same price for another size is
    # nothing to pay, whatever cents backing PPN out of each leaves.
    difference = figures["shelf_total"] - (paid if paid is not None else credit)
    step = settings_for(outlet).rounding_step
    if difference > 0:
        owed = _round_payable(difference, step)
    elif step and step > 1:                 # handed back rounded up to the outlet's step, in the buyer's favour
        owed = -(-difference / step).to_integral_value(ROUND_CEILING) * step
    else:
        owed = -(-difference).quantize(Decimal(1), ROUND_HALF_UP)
    target = credit + owed
    if target <= 0:
        raise PosError("Harga barang pengganti tidak wajar.")
    if owed < 0 and -owed > drawer_balance(register):
        raise PosError(f"Uang di laci kasir {register.code} tinggal {rp(drawer_balance(register))}, kurang untuk "
            f"mengembalikan {rp(-owed)}. Catat kas masuk ke laci lebih dulu.")
    cleaned, tendered = _clean_tenders(store, tenders, owed) if owed > 0 else ([], ZERO)
    name = invoice.buyer_name or WALK_IN
    try:
        replacement = create_sales_invoice(store, lines=figures["lines"], buyer_name=name, issued_on=today,
            channel="pos", customer=sale.customer, on_credit=True, due_date=today, actor=actor, warehouse=outlet,
            number_series="POS", rounding=target - figures["invoice_total"], cost_center=outlet.cost_center,
            notes=f"Pengganti dari struk {sale.number} (tukar barang).")
        used = min(credit, target)
        credit_payment = apply_credit(replacement, used, today, actor=actor)
        change = tendered - owed if owed > 0 else -owed
        new = PosSale.objects.create(store=store, register=register, shift=shift, invoice=replacement,
            cashier=actor, customer=sale.customer, number=_next_number(register, today), total=target,
            tendered=used + tendered, change=change, idem_key=idem_key, token=secrets.token_urlsafe(18),
            exchanged_from=sale, cart=[{"name": line["name"], "sku": line["sku"], "qty": int(line["qty"]),
                "price": str(line["unit_price"]), "discount": str(line["discount"]),
                "total": str(line["qty"] * line["unit_price"] - line["discount"]),
                **({"price_list": price_list.pk} if price_list else {})} for line in cart])
        PosTender.objects.create(sale=new, method=PosTender.EXCHANGE, amount=used, tendered=used,
            reference=note.number, payment=credit_payment if isinstance(credit_payment, InvoicePayment) else None)
        give_back = change if owed > 0 else ZERO
        for tender in cleaned:
            applied = tender["amount"]
            if tender["method"] == PosTender.CASH and give_back:
                given = min(give_back, applied)
                applied, give_back = applied - given, give_back - given
            payment = None
            if applied > 0:
                account = register.cash_account if tender["method"] == PosTender.CASH else tender["bank_account"]
                payment = record_payment(replacement, applied, today, PAYMENT_METHOD[tender["method"]],
                    reference=tender["reference"], note=f"Struk {new.number}", user=actor, bank_account=account)
            PosTender.objects.create(sale=new, method=tender["method"], amount=applied, tendered=tender["amount"],
                reference=tender["reference"], payment=payment)
        if owed < 0:
            refund_credit(store, sale.customer, name, -owed, today, bank_account=register.cash_account, actor=actor)
    except (InvoiceError, ReceiptError, LedgerError) as error:
        raise PosError(str(error)) from error
    InvoiceExchange.objects.create(store=store, original_invoice=invoice, original_item=item, quantity=quantity,
        condition=condition, credit_note=note, replacement_invoice=replacement, replacement_product=product,
        replacement_variant=variant, replacement_sku=cart[0]["sku"], reason=(reason or "").strip()[:200],
        created_by=actor)
    replacement.refresh_from_db()  # the credit and the tenders settled it
    Order.objects.filter(pk=replacement.order_id).update(status="completed")
    OrderStatusEvent.objects.create(order_id=replacement.order_id, status="completed",
        note=f"Tukar barang di kasir {register.code} · struk {new.number} (dari {sale.number})")
    audit_log(store, actor, "pos.exchange", shift, struk=new.number, dari=sale.number, nota=note.number,
        barang=item.sku or item.description, pengganti=cart[0]["sku"], selisih=owed)
    return new


def catalog(store, outlet):
    """What the register can sell, one entry per thing on the shelf: a product without sizes (``id`` its
    pk) or each active size of a product (``id`` ``"v<pk>"``, 2026-12-17), with the shelf price, what this
    outlet holds (``None``: not stock-tracked, e.g. a service) and ``codes``: barcode and SKU aliases, so a
    scanner finds it by any code printed on the goods. ``units`` are its larger units ``[name, pcs, barcode]``: the
    screen turns "1 dus" into its pcs, so the receipt, stock and harga grosir only ever count pcs."""
    from django.db.models import Exists, OuterRef

    from apps.catalog.models import (
        InventoryLevel,
        Product,
        ProductUnit,
        ProductVariant,
        SkuAlias,
        VariantStock,
    )
    units = defaultdict(list)
    for product_id, name, factor, barcode in ProductUnit.objects.filter(product__store=store, is_active=True).values_list(
            "product_id", "name", "factor", "barcode"):
        units[product_id].append([name, factor, barcode])
    here = {level.product_id: level.available for level in InventoryLevel.objects.filter(warehouse=outlet)}
    tracked = set(InventoryLevel.objects.filter(warehouse__store=store).values_list("product_id", flat=True))
    aliases = {}
    for alias, product_id, variant_id in SkuAlias.objects.filter(store=store).values_list(
            "alias", "product_id", "variant_id"):
        aliases.setdefault(("v", variant_id) if variant_id else ("p", product_id), []).append(alias)
    sized = ProductVariant.objects.filter(product=OuterRef("pk"), is_active=True)
    products = Product.objects.filter(store=store, is_active=True).annotate(sized=Exists(sized)).filter(
        sized=False).select_related("category").prefetch_related("wholesale_prices")
    items = [{"id": product.id, "name": product.name, "variant": "", "sku": product.sku,
        "codes": [code for code in [product.barcode, *aliases.get(("p", product.id), [])] if code],
        "price": float(product.price), "category": product.category.name if product.category_id else "",
        "pid": product.id, "tiers": form_tiers(product), "base": product.base_unit or "pcs", "units": units.get(product.id, []),
        "stock": here.get(product.id, 0) if product.id in tracked else None} for product in products]
    from apps.kitchen.services import can_make, ingredient_only
    makes, hidden = can_make(store, outlet), ingredient_only(store)   # dishes from what the shelf allows; no bare ingredients
    items = [item for item in items if item["id"] not in hidden]
    for item in items:
        if (item["id"], None) in makes:
            item["stock"] = (item["stock"] or 0) + makes[(item["id"], None)]
    at_outlet = dict(VariantStock.objects.filter(warehouse=outlet).values_list("variant_id", "on_hand"))
    variants = ProductVariant.objects.filter(product__store=store, product__is_active=True, is_active=True
        ).select_related("product__category").prefetch_related("product__wholesale_prices")
    for variant in variants:
        product = variant.product
        items.append({"id": f"v{variant.id}", "name": product.name, "variant": variant.name, "sku": variant.sku,
            "codes": [code for code in [variant.barcode, *aliases.get(("v", variant.id), [])] if code],
            "price": float(variant.effective_price), "category": product.category.name if product.category_id else "",
            "pid": product.id, "tiers": form_tiers(product, variant),
            "stock": max(0, min(variant.available_stock, at_outlet.get(variant.id, 0)))
                + makes.get((product.id, variant.id), 0)})
    return sorted(items, key=lambda item: (item["name"].lower(), item["variant"].lower()))


def shift_summary(shift):
    """Figures for the shift page and the Z report."""
    sales = shift.sales.filter(status=PosSale.PAID)
    totals = sales.aggregate(count=Count("pk"), total=Sum("total", default=ZERO))
    labels = dict(PosTender.METHODS)
    by_method = {row["method"]: row for row in PosTender.objects.filter(sale__in=sales).values("method").annotate(
        amount=Sum("amount", default=ZERO), count=Count("pk"))}
    tenders = [{"method": code, "label": labels[code], "amount": by_method.get(code, {}).get("amount", ZERO),
        "count": by_method.get(code, {}).get("count", 0)} for code, _label in PosTender.METHODS
        if code != PosTender.EXCHANGE or code in by_method]
    expected = drawer_balance(shift.register) if shift.is_open else shift.expected_cash
    return {"count": totals["count"], "total": totals["total"], "tenders": tenders,
        "cash_sales": by_method.get(PosTender.CASH, {}).get("amount", ZERO), "opening_float": shift.opening_float,
        "expected_cash": expected, "voided": shift.sales.filter(status=PosSale.VOID).count(),
        "exchanges": sales.filter(exchanged_from__isnull=False).count()}


# ---------------------------------------------------------------------------
# Selling
# ---------------------------------------------------------------------------

def _round_payable(amount, step):
    """What the buyer pays: whole rupiah, or rounded down to Rp100 / Rp500 in the buyer's favour."""
    if step and step > 1:
        return (amount / step).to_integral_value(ROUND_FLOOR) * step
    return amount.quantize(Decimal(1), ROUND_HALF_UP)


def price_list_for(outlet, customer):
    """The price list this customer pays at this outlet's register, or None for the shelf price."""
    chosen = customer.price_list if customer is not None and customer.price_list_id else None
    return chosen if chosen and chosen.is_active and settings_for(outlet).customer_prices else None


def sale_price_list(sale):
    """The list a receipt was priced from (kept on its cart), so a swap later stays at the buyer's own prices."""
    used = next((line.get("price_list") for line in sale.cart or [] if line.get("price_list")), None)
    return PriceList.objects.filter(store=sale.store, pk=used).first() if used else None


def _clean_cart(store, lines, price_list=None, units=None):
    """Each line names a product without sizes, or one size (``variant``) of a product: a product that has
    sizes is never sold from itself, the register must name which size leaves the shelf. ``price_list`` replaces the
    shelf price of the items it prices; harga grosir lowers it by the quantity on the receipt (``units``: the quantity of
    the receipt being exchanged)."""
    cart = []
    for line in lines:
        product, variant = line.get("product"), line.get("variant")
        if variant is not None:
            if variant.product.store_id != store.id or not variant.is_active:
                raise PosError("Varian tidak ditemukan.")
            product = variant.product
        if product is None or product.store_id != store.id:
            raise PosError("Produk tidak ditemukan.")
        if variant is None and product.variants.filter(is_active=True).exists():
            raise PosError(f"{product.name} punya ukuran/varian; pilih ukurannya.")
        name = f"{product.name} / {variant.name}" if variant else product.name
        try:
            qty = Decimal(str(line.get("qty") or 0))
        except ArithmeticError as exc:
            raise PosError("Jumlah tidak dikenali.") from exc
        if qty <= 0 or qty != qty.to_integral_value():
            raise PosError(f"Jumlah {name} harus bilangan bulat lebih dari nol.")
        own = list_price(price_list, product, variant)
        shelf = _money(own if own is not None else variant.effective_price if variant else product.price)
        cart.append({"product": product, "variant": variant, "name": name, "unit_price": shelf,
            "sku": variant.sku if variant else product.sku, "qty": qty, "discount": _money(line.get("discount"))})
    if not cart:
        raise PosError("Keranjang masih kosong.")
    quantity_prices(cart, lambda line: True, units)
    for line, asked in zip(cart, lines, strict=True):
        line["shelf"] = line["unit_price"]
        if asked.get("unit_price") not in (None, ""):
            line["unit_price"] = _money(asked["unit_price"])
        if line["unit_price"] < 0 or line["discount"] < 0 or line["discount"] > line["qty"] * line["unit_price"]:
            raise PosError(f"Harga atau diskon {line['name']} tidak wajar.")
    return cart


def _check_authority(store, cashier, cart, ticket_discount, limit_pct):
    """A cashier sells at the shelf price and discounts up to the outlet's limit; beyond that it takes
    someone holding ``pos.discount_override``."""
    if permissions.can(cashier, store, "pos.discount_override"):
        return
    for line in cart:
        if line["unit_price"] != line["shelf"]:
            raise PosError(f"Harga {line['name']} berbeda dari harga jual. Minta manajer mengubahnya.")
    gross = sum((line["qty"] * line["unit_price"] for line in cart), ZERO)
    given = sum((line["discount"] for line in cart), ZERO) + ticket_discount
    if gross and given * 100 > gross * Decimal(limit_pct):
        raise PosError(f"Diskon melebihi batas kasir ({limit_pct:.0f}%). Minta persetujuan manajer.")


def quote(store, outlet, cart, ticket_discount=0):
    """What a cart comes to: the invoice lines and discount (before PPN), the invoice total, what the
    buyer pays after rounding, and the rounding to book."""
    config = settings_for(outlet)
    ticket_discount = _money(ticket_discount)
    inclusive = bool(config.prices_include_tax and tax_profile(store).is_pkp and store.tax_rate)
    shelf_total = sum((line["qty"] * line["unit_price"] - line["discount"] for line in cart), ZERO)
    if ticket_discount > shelf_total:
        raise PosError("Diskon melebihi nilai belanja.")
    convert = (lambda value: exclusive_price(store, value)) if inclusive else _money
    lines = [{"product": line["product"], "variant": line.get("variant"), "qty": line["qty"], "unit_price": convert(line["unit_price"]),
        "discount": convert(line["discount"])} for line in cart]
    discount = convert(ticket_discount)
    _subtotal, tax, invoice_total = price_lines(lines, discount, 0, store=store)
    payable = _round_payable(shelf_total - ticket_discount if inclusive else invoice_total, config.rounding_step)
    return {"lines": lines, "discount": discount, "tax": tax, "invoice_total": invoice_total, "payable": payable,
        "rounding": payable - invoice_total, "inclusive": inclusive, "shelf_total": shelf_total,
        "net": sum((line_net(line) for line in lines), ZERO) - discount}


def _clean_tenders(store, tenders, payable):
    cleaned, non_cash = [], ZERO
    for tender in tenders:
        method, amount = tender.get("method"), _money(tender.get("amount"))
        if method not in PAYMENT_METHOD:
            raise PosError("Cara bayar tidak dikenal.")
        if amount <= 0:
            continue
        account = tender.get("bank_account")
        if method == PosTender.TRANSFER and (account is None or account.store_id != store.id):
            raise PosError("Pilih rekening bank yang menerima transfer.")
        if method != PosTender.CASH:
            non_cash += amount
        cleaned.append({"method": method, "amount": amount, "reference": (tender.get("reference") or "").strip()[:120],
            "bank_account": account if method == PosTender.TRANSFER else None})
    tendered = sum((t["amount"] for t in cleaned), ZERO)
    if non_cash > payable:
        raise PosError("Pembayaran non-tunai melebihi total belanja.")
    if tendered < payable:
        raise PosError(f"Pembayaran kurang {rp(payable - tendered)}.")
    return cleaned, tendered


def _next_number(register, today):
    """``KMG-K1-20261117-0042``: outlet, register, day, running number. The caller holds the shift's
    row lock, so two tablets on one register cannot draw the same number."""
    prefix = f"{register.outlet.code}-{register.code}-{today:%Y%m%d}-"
    last = PosSale.objects.filter(store=register.store, number__startswith=prefix).order_by("-number").first()
    return f"{prefix}{(int(last.number.rsplit('-', 1)[1]) if last else 0) + 1:04d}"


def find_customers(store, text, limit=6, outlet=None):
    """Customers a cashier may mean: a part of the name, or at least four digits of the phone number in any spelling.
    Only the end of a number is shown: the register helps to recognise a buyer, it is no customer list."""
    text = (text or "").strip()
    words, digits = customer_match.text_key(text).split(), "".join(c for c in text if c.isdigit())
    if len(text) < 3:
        return []
    digits = "0" + digits[2:] if digits.startswith("62") else digits
    found, lists = [], {}
    if outlet is not None and settings_for(outlet).customer_prices:
        lists = dict(PriceList.objects.filter(store=store, is_active=True).values_list("pk", "name"))
    rows = Customer.objects.filter(store=store).exclude(status=Customer.STATUS_BLOCKED).order_by("name", "pk")
    for pk, name, company, phone, price_list in rows.values_list("pk", "name", "company_name", "phone",
            "price_list_id").iterator():
        key, label = customer_match.phone_key(phone), customer_match.text_key(f"{name} {company}")
        if (words and all(word in label for word in words)) or (len(digits) >= 4 and digits in key):
            found.append({"id": str(pk), "name": name, "company": company, "phone": f"•••• {key[-4:]}" if key else "",
                "list": lists.get(price_list, "")})
            if len(found) == limit:
                break
    return found


def customer_for(store, name, phone, *, actor=None):
    """The customer with this phone number, else a new one under the name typed. No number: no customer (the name
    alone stays on the receipt, as before)."""
    phone = (phone or "").strip()[:30]
    if not phone:
        return None
    if not customer_match.phone_key(phone):
        raise PosError("Nomor HP pembeli tidak lengkap.")
    customer = customer_match.by_phone(store, phone)
    if customer is None:
        name = (name or "").strip()[:120] or f"Pelanggan {phone[-4:]}"
        customer = Customer.objects.create(store=store, name=name, phone=phone, status=Customer.STATUS_ACTIVE,
            source=Customer.SOURCE_POS)
        audit_log(store, actor, "customer.created", customer, name=name, source="kasir")
    return customer


@transaction.atomic
def sell(register, *, cashier, lines, tenders, customer=None, buyer_name="", ticket_discount=0, note="",
        idem_key="", phone=""):
    """Ring up one receipt: the invoice (stock off this outlet, HPP, PPN), one payment per tender, and
    the receipt itself. ``lines`` is ``[{"product" or "variant", "qty", "unit_price"?, "discount"?}]`` at shelf
    prices; ``tenders`` is ``[{"method", "amount", "reference"?, "bank_account"?}]`` with the cash
    amount as handed over (change is worked out here). Returns the ``PosSale``; the same ``idem_key``
    returns the first sale again. ``phone`` names the customer when none is given (``customer_for``)."""
    store, idem_key = register.store, (idem_key or "").strip()[:64]
    if idem_key:
        earlier = PosSale.objects.filter(store=store, idem_key=idem_key).first()
        if earlier:
            return earlier
    shift = open_shift_of(register, lock=True)
    if shift is None:
        raise PosError("Buka shift kasir lebih dulu.")
    if idem_key:
        # Again under the lock: a tablet that gave up waiting sends the same receipt while the first is still saving.
        earlier = PosSale.objects.filter(store=store, idem_key=idem_key).first()
        if earlier:
            return earlier
    if not permissions.can(cashier, store, "pos.sell"):
        raise PosError("Anda tidak punya hak menjual di kasir.")
    outlet, today = register.outlet, timezone.localdate()
    price_list = price_list_for(outlet, customer)          # only a customer picked by name, never a number typed
    cart = _clean_cart(store, lines, price_list)
    ticket_discount = _money(ticket_discount)
    _check_authority(store, cashier, cart, ticket_discount, settings_for(outlet).max_discount_pct)
    figures = quote(store, outlet, cart, ticket_discount)
    payable = figures["payable"]
    if payable <= 0:
        raise PosError("Total belanja harus lebih dari nol.")
    cleaned, tendered = _clean_tenders(store, tenders, payable)
    customer = customer or customer_for(store, buyer_name, phone, actor=cashier)
    name = (buyer_name or "").strip() or (customer.name if customer else WALK_IN)
    try:
        invoice = create_sales_invoice(store, lines=figures["lines"], buyer_name=name, issued_on=today,
            channel="pos", customer=customer, discount=figures["discount"], on_credit=True, due_date=today,
            actor=cashier, warehouse=outlet, number_series="POS", rounding=figures["rounding"],
            cost_center=outlet.cost_center, notes=(note or "").strip()[:300],
            phone=(customer.phone if customer else "") or "-", early_pay_percent=0)   # paid here: no terms to offer
        change = tendered - payable
        sale = PosSale.objects.create(store=store, register=register, shift=shift, invoice=invoice, cashier=cashier,
            customer=customer, number=_next_number(register, today), total=payable, tendered=tendered,
            change=change, idem_key=idem_key, token=secrets.token_urlsafe(18), discount=ticket_discount,
            cart=[{"name": line["name"], "sku": line["sku"], "qty": int(line["qty"]),
                "price": str(line["unit_price"]), "discount": str(line["discount"]),
                "total": str(line["qty"] * line["unit_price"] - line["discount"]),
                **({"price_list": price_list.pk} if price_list else {})} for line in cart])
        for tender in cleaned:
            applied = tender["amount"]
            if tender["method"] == PosTender.CASH and change:
                given = min(change, applied)
                applied, change = applied - given, change - given
            payment = None
            if applied > 0:
                account = register.cash_account if tender["method"] == PosTender.CASH else tender["bank_account"]
                payment = record_payment(invoice, applied, today, PAYMENT_METHOD[tender["method"]],
                    reference=tender["reference"], note=f"Struk {sale.number}", user=cashier, bank_account=account)
            PosTender.objects.create(sale=sale, method=tender["method"], amount=applied, tendered=tender["amount"],
                reference=tender["reference"], payment=payment)
    except InvoiceError as exc:
        raise PosError(str(exc)) from exc
    invoice.refresh_from_db()  # the payments settled it
    # Handed over at the counter: nothing to pack or ship, so it never enters the Pesanan work queues.
    Order.objects.filter(pk=invoice.order_id).update(status="completed")
    OrderStatusEvent.objects.create(order_id=invoice.order_id, status="completed",
        note=f"Diserahkan di kasir {register.code} · struk {sale.number}")
    invoice.order.status = "completed"
    audit_log(store, cashier, "pos.sale", sale, struk=sale.number, total=payable, register=register.code,
        **({"daftar_harga": price_list.name, "pelanggan": customer.name} if price_list else {}))
    return sale
