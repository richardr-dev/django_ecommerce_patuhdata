"""Utang usaha: supplier bills and their payments, each posted to the ledger as it happens.

A bill books what was bought (stock or an expense) against Utang usaha; a payment moves the
debt out of the bank. Voiding reverses the entry instead of deleting it."""
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from apps.shops.currency import angka

from .ledger import (
    CASH,
    EQUITY,
    GRNI,
    INPUT_VAT,
    PAYABLE,
    PURCHASE_VARIANCE,
    WITHHELD,
    LedgerError,
    post_entry,
    register_backlog,
    reverse_source,
    unposted,
)
from .models import Bill, BillItem, BillPayment

UNPOSTED_STATUSES = {Bill.STATUS_DRAFT, Bill.STATUS_VOID}


class PayableError(ValueError):
    pass


def _can_credit_input_vat(store):
    from apps.tax.services import tax_profile  # tax builds on accounting, so import late

    return tax_profile(store).is_pkp


def post_bill(bill, *, strict=False, actor=None):
    """Only a PKP may credit PPN masukan; for everyone else the PPN is part of the cost."""
    if bill.is_opening:
        # Carried over from the old books: the purchase was booked there, so only the debt comes over,
        # on the day these books start.
        from .opening import existing
        start = existing(bill.store)
        return post_entry(bill.store, date=start.date if start else bill.bill_date, actor=actor,
            source=("bill", bill.pk), memo=f"Saldo awal utang {bill.supplier.name} {bill.number}".strip(),
            amounts={EQUITY: bill.total, PAYABLE: -bill.total})
    vat = bill.tax if _can_credit_input_vat(bill.store) else Decimal(0)
    memo = f"Tagihan {bill.supplier.name} {bill.number}".strip()
    receipt = getattr(bill, "goods_receipt", None)
    if receipt:
        # The goods were booked at receipt: the bill clears GRNI, and only the price difference
        # (and the PPN a non-PKP cannot credit) is new cost.
        received = receipt.value
        amounts = {GRNI: received, PURCHASE_VARIANCE: bill.total - vat - received, INPUT_VAT: vat,
            PAYABLE: -bill.total}
    else:
        amounts = {bill.category: bill.total - vat, INPUT_VAT: vat, PAYABLE: -bill.total}
    return post_entry(bill.store, date=bill.bill_date, strict=strict, actor=actor,
        source=("bill", bill.pk), cost_center=bill.cost_center, memo=memo, amounts=amounts)


def post_bill_payment(payment, *, strict=False, actor=None):
    bill = payment.bill
    bank_code = payment.bank_account.account.code if payment.bank_account_id else CASH
    if payment.advance_id:
        from .ledger import SUPPLIER_ADVANCE
        amounts = {PAYABLE: payment.amount, SUPPLIER_ADVANCE: -payment.amount}
        memo = f"Tagihan {bill.supplier.name} {bill.number} dibayar dari uang muka {payment.advance.number}"
    elif payment.foreign_amount is not None:
        from . import fx
        amounts = fx.payment_amounts(payment, bank_code)
        memo = (f"Bayar tagihan {bill.supplier.name} {bill.number} {bill.currency} {angka(payment.foreign_amount, 2)} "
            f"kurs {angka(payment.rate, 2)}")
    else:
        amounts = {PAYABLE: payment.amount, WITHHELD: -payment.withheld, bank_code: -(payment.amount - payment.withheld)}
        memo = f"Bayar tagihan {bill.supplier.name} {bill.number}".strip()
    return post_entry(bill.store, date=payment.paid_on, strict=strict, actor=actor,
        source=("bill_payment", payment.pk), memo=memo, amounts=amounts)


def _find_goods(store, sku):
    """The product (and variant) a bill line buys, from its SKU; (None, None) for a line that
    is not goods."""
    from apps.catalog.models import Product, ProductVariant

    sku = (sku or "").strip()
    if not sku:
        return None, None
    variant = ProductVariant.objects.select_related("product").filter(product__store=store,
        sku=sku).first()
    if variant:
        return variant.product, variant
    return Product.objects.filter(store=store, sku=sku).first(), None


@transaction.atomic
def receive_bill(bill, *, warehouse=None, actor=None, lots=None):
    """Terima barang: put the goods a bill bought on the shelf and fold their cost into each
    item's average cost. Lines already received are skipped, so it is safe to repeat.
    ``lots`` ``{bill item id: (code, expiry date or None)}``: the lot each line of a product that tracks lots joins
    (``orders/lots.py``); a line without one gets ``<bill number>-<yymmdd>-<n>``, as a goods receipt does, so the
    units never fall into the lot drawn last. Returns the number of units received."""
    from apps.orders.lots import receiving
    from apps.orders.stock import StockError, receive_goods

    lots = lots or {}

    bill = Bill.objects.select_for_update().get(pk=bill.pk)
    if bill.status in UNPOSTED_STATUSES:
        raise PayableError("Tagihan ini tidak bisa diterima barangnya.")
    # What the supplier charged beyond the lines is part of what the goods cost, unless the
    # seller credits it back as PPN masukan.
    uplift = Decimal(0) if _can_credit_input_vat(bill.store) or not bill.subtotal else (
        bill.tax / bill.subtotal)
    received = 0
    for item in bill.items.select_for_update(of=("self",)).select_related("product", "variant"):
        if not item.product_id:
            continue
        if item.quantity != int(item.quantity):
            raise PayableError(f"Jumlah barang {item.description} harus bilangan bulat.")
        pending = int(item.quantity) - item.received_quantity
        if pending <= 0:
            continue
        unit_cost = (item.unit_price * (1 + uplift)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        code, expiry = lots.get(item.pk) or ("", None)
        code = (code or "").strip()[:60]
        if item.product.tracks_lots and not code:
            today = timezone.localdate()
            code = f"{(bill.number or 'TG').replace(' ', '')[:40]}-{today:%y%m%d}-{item.pk}"
        if expiry and not item.product.tracks_lots:
            expiry = None
        try:
            with receiving(code if item.product.tracks_lots else "", expiry):
                receive_goods(store=bill.store, product=item.product, variant=item.variant,
                    quantity=pending, unit_cost=unit_cost, warehouse=warehouse, actor=actor,
                    reason=f"Barang masuk dari {bill.supplier.name} {bill.number}".strip(),
                    source=("bill", bill.pk))
        except StockError as error:
            raise PayableError(str(error)) from error
        item.received_quantity += pending
        item.save(update_fields=["received_quantity"])
        received += pending
    return received


def _per_base_unit(line):
    """Turn a line typed in a larger unit into base units; ``amount`` stays exactly what was typed."""
    from apps.catalog.units import factor, known, per_base
    line["amount"] = line["qty"] * line["unit_price"]
    unit, product = (line.get("unit") or "").strip()[:20], line["product"]
    if not unit or product is None or line["variant"] is not None:
        return
    if not known(product, unit):
        raise PayableError(f"Satuan {unit} belum terdaftar untuk {product.name}. Tambahkan di Satuan barang dulu.")
    times = factor(product, unit)
    if times == 1:
        return
    if line["qty"] * times != int(line["qty"] * times):
        raise PayableError(f"Jumlah {product.name} harus menjadi {product.base_unit or 'pcs'} yang bulat.")
    line["description"] = f"{line['description'][:160]} ({line['qty'].normalize():f} {unit})"
    line["qty"], line["unit_price"] = line["qty"] * times, per_base(line["unit_price"], times)
    if line.get("foreign_unit_price") is not None:
        line["foreign_unit_price"] = (line["foreign_unit_price"] / times).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


@transaction.atomic
def create_bill(store, *, supplier, lines, bill_date, due_date=None, number="", tax=Decimal(0),
        category="1400", notes="", actor=None, cost_center=None, receipt=None, opening=False, currency="",
        rate=None):
    """``lines`` is a list of dicts with description, qty, unit_price. ``receipt`` is the goods
    receipt this bill invoices: its stock is already on the shelf, so the lines count as received.
    A line may carry ``unit`` ("sak"): qty and price are then per that Satuan barang, the bill keeps the exact amount
    and the goods are counted and priced per base unit (2 sak × 312.500 = 50.000 gram).
    ``currency`` + ``rate``: the prices and ``tax`` are in that foreign currency and are converted at ``rate``
    (``fx.py``); the bill keeps both."""
    from . import fx
    currency = (currency or "").upper()
    if fx.foreign(store, currency):
        fx.check_currency(currency)
        if rate is None or Decimal(rate) <= 0:
            raise PayableError(f"Isi kurs {currency} pada tanggal tagihan.")
        if receipt or opening:
            raise PayableError("Tagihan mata uang asing belum bisa dibuat dari penerimaan barang atau saldo awal.")
        rate = Decimal(rate)
        foreign_total = sum((Decimal(line["qty"]) * Decimal(line["unit_price"]) for line in lines), Decimal(0)) + tax
        for line in lines:
            line["foreign_unit_price"] = Decimal(line["unit_price"])
            line["unit_price"] = fx.to_book(line["unit_price"], rate)
        tax = fx.to_book(tax, rate)
    else:
        currency, rate, foreign_total = "", None, None
    if category not in dict(Bill._meta.get_field("category").choices):
        raise PayableError("Kategori tagihan tidak dikenal.")
    if not lines:
        raise PayableError("Tambahkan minimal satu item.")
    if tax < 0:
        raise PayableError("PPN tidak boleh negatif.")
    for line in lines:
        line["product"], line["variant"] = _find_goods(store, line.get("sku", ""))
        if line.get("sku") and not line["product"]:
            raise PayableError(f"SKU {line['sku']} tidak ada di katalog.")
        _per_base_unit(line)
    subtotal = sum((line["amount"] for line in lines), Decimal(0))
    if subtotal <= 0:
        raise PayableError("Total tagihan harus lebih dari nol.")
    bill = Bill.objects.create(store=store, supplier=supplier, number=number, category=category,
        bill_date=bill_date, due_date=due_date, subtotal=subtotal, tax=tax, total=subtotal + tax,
        notes=notes, created_by=actor, cost_center=cost_center, is_opening=opening, currency=currency, rate=rate,
        foreign_total=foreign_total)
    BillItem.objects.bulk_create(BillItem(bill=bill, description=line["description"],
        quantity=line["qty"], unit_price=line["unit_price"], product=line["product"],
        foreign_unit_price=line.get("foreign_unit_price"),
        variant=line["variant"], line_total=line["amount"],
        received_quantity=int(line["qty"]) if receipt and line["product"] else 0) for line in lines)
    if receipt:
        receipt.bill = bill
        receipt.status = "billed"
        receipt.save(update_fields=["bill", "status"])
        bill = Bill.objects.get(pk=bill.pk)  # so bill.goods_receipt resolves
    try:
        post_bill(bill, strict=True, actor=actor)
    except LedgerError as error:
        raise PayableError(str(error)) from error
    return bill


@transaction.atomic
def pay_bill(bill, *, amount=None, paid_on, method="transfer", reference="", actor=None,
        bank_account=None, withholding=None, foreign_amount=None, rate=None):
    """``withholding`` is ``(kind, rate)``: PPh held back from this payment (on the part before PPN).
    A foreign-currency bill is paid with ``foreign_amount`` at ``rate`` instead of ``amount`` (``fx.settle``)."""
    bill = Bill.objects.select_for_update().get(pk=bill.pk)
    if bill.status in UNPOSTED_STATUSES:
        raise PayableError("Tagihan ini tidak bisa dibayar.")
    if bill.currency:
        return _pay_foreign(bill, foreign_amount=foreign_amount, rate=rate, paid_on=paid_on, method=method,
            reference=reference, actor=actor, bank_account=bank_account, withholding=withholding)
    if method == "advance":
        raise PayableError("Pakai uang muka lewat \"Pakai uang muka\" di halaman tagihan.")
    if amount is None or amount <= 0:
        raise PayableError("Jumlah pembayaran harus lebih dari nol.")
    if amount > bill.amount_due:
        raise PayableError(f"Pembayaran melebihi sisa tagihan (Rp{angka(bill.amount_due)}).")
    payment = BillPayment.objects.create(bill=bill, paid_on=paid_on, amount=amount,
        method=method, reference=reference, recorded_by=actor, bank_account=bank_account)
    if withholding:
        from . import withholding as pph
        kind, rate = withholding
        base = (amount * bill.subtotal / bill.total).quantize(Decimal(1), rounding=ROUND_HALF_UP) if bill.total else amount
        try:
            held = pph.record(bill.store, kind=kind, date=paid_on, base=base, rate=rate,
                payee_name=bill.supplier.name, payee_npwp=_payee_id(bill.supplier, kind), source_type="bill_payment",
                source_id=payment.pk, actor=actor, payee_country=bill.supplier.country)
        except pph.WithholdingError as error:
            raise PayableError(str(error)) from error
        if held.amount >= amount:
            raise PayableError("PPh yang dipotong tidak boleh sebesar pembayaran.")
        payment.withheld = held.amount
        payment.save(update_fields=["withheld"])
    try:
        post_bill(bill, actor=actor)  # bills older than ledger posting
        post_bill_payment(payment, strict=True, actor=actor)
    except LedgerError as error:
        raise PayableError(str(error)) from error
    bill.status = Bill.STATUS_PAID if bill.amount_due <= 0 else Bill.STATUS_PARTIAL
    bill.save(update_fields=["status"])
    return payment


def _payee_id(supplier, kind):
    """PPh 26 names the payee by its tax number abroad; every other kind by NPWP/NIK."""
    return (supplier.tax_id or supplier.npwp) if kind == "pph26" else supplier.npwp


def _pay_foreign(bill, *, foreign_amount, rate, paid_on, method, reference, actor, bank_account, withholding):
    from . import fx
    if withholding and withholding[0] != "pph26":
        raise PayableError("Tagihan mata uang asing hanya bisa dipotong PPh 26 (penerima di luar negeri).")
    if foreign_amount is None:
        raise PayableError(f"Tagihan {bill.number or ''} dalam {bill.currency}: bayar dari halaman tagihannya, dengan "
            f"jumlah {bill.currency} dan kurs hari bayar.")
    if rate is None or Decimal(rate) <= 0:
        raise PayableError(f"Isi kurs {bill.currency} pada tanggal bayar.")
    try:
        carrying, cash, difference = fx.settle(bill, foreign_amount or 0, rate)
    except fx.FxError as error:
        raise PayableError(str(error)) from error
    payment = BillPayment.objects.create(bill=bill, paid_on=paid_on, amount=carrying, method=method,
        reference=reference, recorded_by=actor, bank_account=bank_account, foreign_amount=foreign_amount,
        rate=Decimal(rate), fx_difference=difference)
    if withholding:
        # PPh 26 on the part before PPN, in the book currency at the day's rate (what the payee is paid in rupiah).
        from . import withholding as pph
        kind, pph_rate = withholding
        base = (cash * bill.subtotal / bill.total).quantize(Decimal(1), rounding=ROUND_HALF_UP) if bill.total else cash
        try:
            held = pph.record(bill.store, kind=kind, date=paid_on, base=base, rate=pph_rate,
                payee_name=bill.supplier.name, payee_npwp=_payee_id(bill.supplier, kind),
                payee_country=bill.supplier.country, source_type="bill_payment", source_id=payment.pk, actor=actor)
        except pph.WithholdingError as error:
            raise PayableError(str(error)) from error
        if held.amount >= cash:
            raise PayableError("PPh yang dipotong tidak boleh sebesar pembayaran.")
        payment.withheld = held.amount
        payment.save(update_fields=["withheld"])
    try:
        post_bill(bill, actor=actor)
        post_bill_payment(payment, strict=True, actor=actor)
    except LedgerError as error:
        raise PayableError(str(error)) from error
    bill.status = Bill.STATUS_PAID if bill.amount_due <= 0 else Bill.STATUS_PARTIAL
    bill.save(update_fields=["status"])
    return payment


def giro_of(payment):
    """The cleared outgoing giro or cheque this payment came from, or None."""
    from apps.tax.models import Giro
    papers = Giro.objects.filter(store=payment.bill.store, direction=Giro.OUT, status=Giro.CLEARED,
        settled_on=payment.paid_on, lines__bill=payment.bill_id).distinct()
    return next((giro for giro in papers if giro.label[:120] == payment.reference), None)


@transaction.atomic
def void_payment(payment, *, reason, actor=None, from_giro=False):
    """Undo one payment recorded on a supplier bill (wrong amount, wrong bill, the transfer came back): its entry is
    reversed, the row removed (the audit log keeps it) and the bill is owed again. PPh held back from it goes with it
    unless it was already deposited. Refused once matched in bank reconciliation, and for a payment that belongs to
    something else (an advance, a giro): that is undone where it was made."""
    from apps.shops.audit import log as audit_log

    from .bank import is_matched
    from .models import Withholding
    payment = BillPayment.objects.select_for_update(of=("self",)).select_related("bill__store", "bill__supplier").get(
        pk=payment.pk)
    bill = Bill.objects.select_for_update().get(pk=payment.bill_id)
    reason = (reason or "").strip()
    if len(reason) < 5:
        raise PayableError("Tulis alasan pembatalan pembayaran (minimal 5 huruf).")
    if payment.advance_id:
        raise PayableError("Pembayaran ini dari uang muka. Pakai \"Batalkan pemakaian\".")
    if not from_giro and (giro := giro_of(payment)):
        raise PayableError(f"Pembayaran ini dari {giro.label}. Batalkan pencairannya di halaman giro itu.")
    if payment.foreign_amount is not None and bill.revaluations.exists():
        raise PayableError("Tagihan valas ini sudah dinilai ulang dengan kurs penutupan, jadi pembayarannya tidak bisa "
            "dibatalkan langsung. Minta akuntan mengoreksinya.")
    if is_matched(entry__source_type="bill_payment", entry__source_id=str(payment.pk), entry__superseded=False):
        raise PayableError("Pembayaran ini sudah dicocokkan dengan mutasi bank. Batalkan pencocokannya dulu di "
            "Rekonsiliasi bank.")
    held = Withholding.objects.filter(store=bill.store, source_type="bill_payment", source_id=str(payment.pk))
    if held.filter(deposit__isnull=False).exists():
        raise PayableError("PPh yang dipotong dari pembayaran ini sudah disetor; pembayarannya tidak bisa dibatalkan.")
    try:
        reverse_source(bill.store, "bill_payment", payment.pk, strict=True, actor=actor,
            memo=f"Pembayaran tagihan {payment.bill.supplier.name} {bill.number} dibatalkan: {reason[:120]}")
    except LedgerError as error:
        raise PayableError(str(error)) from error
    held.delete()   # an undeposited bukti potong of a payment that no longer stands
    amount, paid_on, method = payment.amount, payment.paid_on, payment.method
    payment.delete()
    bill = Bill.objects.get(pk=bill.pk)
    bill.status = (Bill.STATUS_PAID if bill.amount_due <= 0
        else Bill.STATUS_PARTIAL if bill.amount_paid or bill.amount_credited else Bill.STATUS_OPEN)
    bill.save(update_fields=["status"])
    audit_log(bill.store, actor, "bill.payment_voided", bill, amount=amount, paid_on=str(paid_on), method=method,
        reason=reason[:300])
    return bill


@transaction.atomic
def void_bill(bill, *, actor=None):
    bill = Bill.objects.select_for_update().get(pk=bill.pk)
    if bill.status == Bill.STATUS_VOID:
        return bill
    if bill.payments.exists():
        raise PayableError("Tagihan ini punya pembayaran. Batalkan pembayarannya dulu, di Riwayat.")
    try:
        reverse_source(bill.store, "bill", bill.pk, actor=actor,
            memo=f"Pembatalan tagihan {bill.supplier.name} {bill.number}".strip())
    except LedgerError as error:
        raise PayableError(str(error)) from error
    bill.status = Bill.STATUS_VOID
    bill.save(update_fields=["status"])
    from .receipts import reopen_after_void
    reopen_after_void(bill)
    return bill


@register_backlog
def post_unposted_bills():
    posted = 0
    bills = Bill.objects.exclude(status__in=UNPOSTED_STATUSES)
    for bill in unposted(bills, "bill"):
        posted += bool(post_bill(bill))
    payments = BillPayment.objects.exclude(bill__status__in=UNPOSTED_STATUSES)
    for payment in unposted(payments, "bill_payment"):
        posted += bool(post_bill_payment(payment))
    return posted


# ---------------------------------------------------------------------------
# Umur utang: what is owed to each supplier, and for how long
# ---------------------------------------------------------------------------

AGING_BUCKETS = [("current", "Belum jatuh tempo"), ("d30", "1–30 hari"), ("d60", "31–60 hari"),
    ("d90", "61–90 hari"), ("over", "Lebih dari 90 hari")]


def _bucket(bill, as_of):
    late = (as_of - (bill.due_date or bill.bill_date)).days
    return ("current" if late <= 0 else "d30" if late <= 30 else "d60" if late <= 60
        else "d90" if late <= 90 else "over")


def open_bills(store, *, supplier_id=None):
    bills = Bill.objects.filter(store=store, status__in=[Bill.STATUS_OPEN, Bill.STATUS_PARTIAL,
        Bill.STATUS_OVERDUE]).select_related("supplier").prefetch_related("payments")
    if supplier_id:
        bills = bills.filter(supplier_id=supplier_id)
    return [bill for bill in bills.order_by("due_date", "bill_date") if bill.amount_due > 0]


def aging(store, as_of):
    """Open balance per supplier split into age buckets, largest first. Matches the
    Utang usaha account for bills."""
    parties = {}
    for bill in open_bills(store):
        row = parties.setdefault(bill.supplier_id, {"name": bill.supplier.name,
            "supplier_id": bill.supplier_id, "total": Decimal(0), "bills": 0,
            **{key: Decimal(0) for key, _ in AGING_BUCKETS}})
        due = bill.amount_due
        row[_bucket(bill, as_of)] += due
        row["total"] += due
        row["bills"] += 1
    rows = sorted(parties.values(), key=lambda row: -row["total"])
    totals = {key: sum((row[key] for row in rows), Decimal(0)) for key, _ in AGING_BUCKETS}
    totals["total"] = sum((row["total"] for row in rows), Decimal(0))
    return rows, totals


def due_soon(store, as_of, days=7):
    """Bills to pay within ``days``, soonest first (overdue ones lead)."""
    from datetime import timedelta
    horizon = as_of + timedelta(days=days)
    return [bill for bill in open_bills(store) if bill.due_date and bill.due_date <= horizon]
