"""Writing a sales invoice by hand: the one place that turns lines and buyer details into an
order, its stock movement, and a tax invoice booked on the ledger. The invoice form, quotes
(penawaran), recurring invoices and invoice edits all use it, so they price, tax and post
identically.

A line is ``{"product": Product or None, "description": str, "qty", "unit_price", "discount"}``.
A product line moves stock and books its cost; a line without a product (a service, a delivery
fee) is only revenue. ``discount`` is the line's own discount in rupiah."""
import uuid
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.orders.models import Order, OrderItem, OrderStatusEvent

from .models import Invoice, InvoiceItem
from .services import InvoiceError, exclusive_price, issue_invoice_for_order, money, vat_for

ZERO = Decimal(0)


class StockShortage(InvoiceError):
    """An invoice asked for more than the shelf holds. The invoice is not made: the books would
    show goods leaving that never did."""


def line_net(line):
    """What a line comes to: quantity times price less its own discount (never below zero), rounded half up to the
    cent once, here. Unrounded (1,5 x 33.333,33 = 49.999,995) the subtotal summed the raw figures while each line was
    saved rounded by the database (banker's rounding), so the printed lines need not add up to the subtotal."""
    gross = Decimal(line["qty"]) * Decimal(line["unit_price"])
    return money(max(gross - Decimal(line.get("discount") or 0), ZERO))


def price_lines(lines, discount=0, shipping=0, *, store, is_pkp=None):
    """``(subtotal, tax, total)`` of ``lines``, with PPN on what is left after the invoice's own
    discount. ``is_pkp`` overrides the store's current tax status (an issued invoice keeps its)."""
    subtotal = sum((line_net(line) for line in lines), ZERO)
    discount, shipping = Decimal(discount or 0), Decimal(shipping or 0)
    base = max(subtotal - discount, ZERO)
    _, tax = vat_for(store, base, is_pkp=is_pkp)
    return subtotal, tax, base + tax + shipping


def from_inclusive(store, lines, discount=0):
    """Lines typed with prices that already include PPN, as the books need them: ``(lines, discount,
    rounding)``. Each unit price and discount is backed out to before PPN (``exclusive_price``); the cents
    that do not come back exactly are ``rounding`` (to Pembulatan 4950), so the invoice total is exactly
    what was typed. A seller who charges no PPN gets the lines back unchanged."""
    discount = Decimal(discount or 0)
    if not vat_for(store, Decimal(100))[1]:
        return lines, discount, ZERO
    converted = [{**line, "unit_price": exclusive_price(store, line["unit_price"]),
        "discount": exclusive_price(store, line.get("discount") or 0)} for line in lines]
    converted_discount = exclusive_price(store, discount)
    typed = max(sum((line_net(line) for line in lines), ZERO) - discount, ZERO)
    _subtotal, _tax, total = price_lines(converted, converted_discount, 0, store=store)
    return converted, converted_discount, money(typed - total)


def check_amounts(lines, discount, shipping, issued_on=None, due_date=None):
    """Invoice-level figures a person types: never negative, the discount never above the lines, and the due date
    not before the invoice date (a negative ongkir used to stop at a database error page)."""
    discount, shipping = Decimal(discount or 0), Decimal(shipping or 0)
    if discount < 0:
        raise InvoiceError("Diskon invoice tidak boleh negatif.")
    if shipping < 0:
        raise InvoiceError("Ongkir tidak boleh negatif.")
    if discount > sum((line_net(line) for line in lines), Decimal(0)):
        raise InvoiceError("Diskon invoice melebihi jumlah barisnya.")
    if issued_on and due_date and due_date < issued_on:
        raise InvoiceError("Jatuh tempo tidak boleh sebelum tanggal invoice.")


def clean_lines(lines):
    """Drop empty rows and refuse a half-filled one."""
    kept = []
    for line in lines:
        product, variant = line.get("product"), line.get("variant")
        if variant is not None:
            if product is None:
                product = variant.product
            if variant.product_id != product.pk:
                raise InvoiceError(f"Varian {variant.sku} bukan milik {product.name}.")
        text = (line.get("description") or "").strip()
        if not product and not text:
            continue
        qty, price = Decimal(line["qty"]), Decimal(line["unit_price"])
        if qty <= 0:
            raise InvoiceError(f"Jumlah “{text or product.name}” harus lebih dari nol.")
        if price < 0:
            raise InvoiceError(f"Harga “{text or product.name}” tidak boleh negatif.")
        if product and qty != qty.to_integral_value():
            raise InvoiceError(f"Jumlah {product.name} harus bilangan bulat.")
        discount = Decimal(line.get("discount") or 0)
        if discount < 0 or discount > qty * price:
            raise InvoiceError(f"Diskon “{text or product.name}” melebihi harga barisnya.")
        from apps.catalog.units import factor as unit_factor
        unit = (line.get("unit") or "").strip()[:20]
        lot = line.get("lot") if product else None
        if lot is not None:
            from apps.orders import lots
            try:
                lots.check_choice(product, variant, lot)
            except lots.LotError as error:
                raise InvoiceError(str(error)) from None
        kept.append({"lot": lot, "product": product, "variant": variant,
            "unit_factor": unit_factor(product, unit) if product else 1,
            "description": text or (f"{product.name} / {variant.name}" if variant else product.name), "qty": qty,
            "unit_price": price, "discount": discount, "unit": (line.get("unit") or "").strip()[:20],
            "note": (line.get("note") or "").strip()[:300],
            "code": (line.get("code") or "").strip()[:60]})
    if not kept:
        raise InvoiceError("Tambahkan minimal satu barang atau jasa.")
    return kept


def _units(line):
    """Base units a line moves: quantity × the factor of its unit (2 dus of 12 = 24)."""
    return int(line["qty"]) * int(line.get("unit_factor") or 1)


def _wants(lines):
    return [(line["product"], _units(line)) for line in lines if line.get("product") and not line.get("variant")]


def _variant_shortages(lines, warehouse=None):
    """``[(variant, wanted, available)]`` for the sizes or colours the shelf (or ``warehouse``) cannot cover."""
    need = {}
    for line in lines:
        variant = line.get("variant")
        if variant is not None:
            held = need.setdefault(variant.pk, [variant, 0])
            held[1] += _units(line)
    short = []
    for variant, wanted in need.values():
        variant.refresh_from_db(fields=["stock", "reserved"])
        available = variant.available_stock
        if warehouse is not None:
            from apps.orders.variant_stock import at
            available = min(available, at(variant, warehouse))
        if available < wanted:
            short.append((variant, wanted, available))
    return short


def _check_stock(store, lines, actor=None, warehouse=None):
    """Refuse an invoice the shelf cannot cover, unless the store allows stok minus and ``actor`` may
    use it. Returns True when the invoice will sell short. With ``warehouse`` only that location's
    shelf is looked at."""
    from apps.orders.deficits import may_sell_short
    from apps.orders.inventory import stock_shortages
    where = f" di {warehouse.name}" if warehouse is not None else ""
    sizes = _variant_shortages(lines, warehouse)
    short = stock_shortages(store, _wants(lines), warehouse)
    if not short and not sizes:
        return False
    detail = "; ".join([f"{product.name} ({product.sku}) butuh {wanted}, tersedia {available}{where}"
        for product, wanted, available in short] + [f"{variant} ({variant.sku}) butuh {wanted}, tersedia "
        f"{available}{where}" for variant, wanted, available in sizes])
    if not store.allow_negative_stock:
        raise StockShortage("Stok tidak cukup: " + detail
            + ". Tambah stok lebih dulu (terima barang dari tagihan supplier atau stok opname), atau izinkan "
            "stok minus di Stok & Produk › Stok minus agar boleh terjual dulu dan ditutup saat barang diterima.")
    if not may_sell_short(store, actor):
        raise StockShortage("Stok tidak cukup: " + detail
            + ". Menjual melebihi stok (stok minus) hanya boleh dilakukan admin atau manajer.")
    no_cost = [product.name for product, _w, _a in short if product.cost_price is None] + [
        str(variant) for variant, _w, _a in sizes if variant.cost_price is None and variant.product.cost_price is None]
    if no_cost:
        raise StockShortage("Stok tidak cukup dan harga pokok belum diisi: " + ", ".join(no_cost)
            + ". Isi harga pokoknya dulu; sistem tidak menebak harga pokok.")
    return True


def _cook(store, lines, actor=None, warehouse=None):
    """Dishes with a recipe are cooked from their ingredients first (``kitchen/services.py``); a company without
    recipes pays one query. Short of ingredients: refused by name, or sold as stok minus where that is allowed."""
    from apps.kitchen.services import RecipeError, cook_for_sale, provisional_costs
    from apps.orders.deficits import may_sell_short
    try:
        return cook_for_sale(store, lines, warehouse=warehouse, actor=actor)
    except RecipeError as error:
        if store.allow_negative_stock and may_sell_short(store, actor):
            provisional_costs(store, lines)
            return []
        raise StockShortage(str(error)) from error


def _build_order(store, *, lines, buyer_name, issued_on, channel, customer, phone, address, notes,
        external_order_id, discount, shipping, status, subtotal, tax, total, order_type="direct",
        courier="", tracking_number="", partner=None):
    extra = {"courier_code": (courier or "").strip().lower()[:40],
        "tracking_number": (tracking_number or "").strip()[:100]}
    if partner is not None:
        # A sale to a mitra (a reseller): billed on this invoice at the mitra's prices, so it is
        # not offered again when the next settlement is made.
        extra.update(consignment_partner=partner, abshop_billing_status="billed")
        # The marketplace the mitra sold on stays known ("Mitra Shopee" on Invoice penjualan).
        extra["ab_shop_source"] = channel if channel in dict(Order.AB_SHOP_SOURCES) else ""
        channel, order_type = "abshop", "reseller_sell_in"
    order = Order.objects.create(store=store, channel=channel, order_type=order_type, **extra,
        customer_name=buyer_name[:120], phone=(phone or "-")[:30],
        shipping_address=(address or "-")[:300], subtotal=subtotal, discount=discount, tax=tax,
        shipping_cost=shipping, total=total, payment_method="manual", delivery_notes=notes[:300],
        external_order_id=external_order_id[:100], customer=customer, idempotency_key=uuid.uuid4().hex)
    Order.objects.filter(pk=order.pk).update(created_at=timezone.make_aware(
        timezone.datetime.combine(issued_on, timezone.datetime.min.time().replace(hour=12))))
    order.refresh_from_db()
    order.save()  # generates the order's number
    for line in lines:
        product = line.get("product")
        if product:
            variant, unit_factor = line.get("variant"), int(line.get("unit_factor") or 1)
            # the shelf counts base units; the price follows
            from apps.catalog.units import per_base
            from apps.settlements.pricing import on_the_day
            OrderItem.objects.create(order=order, product=product, variant=variant, name=product.name,
                sku=variant.sku if variant else product.sku, variant_name=variant.name if variant else "",
                unit_price=per_base(line["unit_price"], unit_factor), quantity=_units(line), line_total=line_net(line),
                **on_the_day(partner, product, variant))
    OrderStatusEvent.objects.create(order=order, status=status,
        note=f"Invoice dibuat manual{' (belum dibayar)' if status == 'pending' else ''} · "
             f"channel: {channel}")
    order.status = status
    order.save(update_fields=["status"])
    return order


def _deduct(order, *, allow_negative=False, actor=None, warehouse=None):
    from apps.orders.inventory import deduct_invoice_stock
    if deduct_invoice_stock(order, allow_negative=allow_negative, actor=actor, warehouse=warehouse):  # someone else took the stock since the check
        raise StockShortage("Stok baru saja berkurang karena penjualan lain. Coba lagi.")


def _buyer_label(buyer_name, company_name):
    company_name = (company_name or "").strip()
    if not company_name:
        return buyer_name
    if buyer_name and buyer_name.strip().lower() != company_name.lower():
        return f"{company_name} ({buyer_name})"
    return company_name


def _write_items(invoice, lines):
    invoice.items.all().delete()
    for line in lines:
        product, variant = line.get("product"), line.get("variant")
        sku = variant.sku if variant else (product.sku if product else line.get("code", ""))
        InvoiceItem.objects.create(invoice=invoice, product=product, variant=variant,
            description=line["description"], sku=sku[:60],
            quantity=line["qty"], unit_price=line["unit_price"], discount=line["discount"],
            unit=line.get("unit", ""), unit_factor=int(line.get("unit_factor") or 1), note=line.get("note", ""),
            line_total=line_net(line), lot=line.get("lot") if product else None)


def _deduct_with_lots(order, lines, *, allow_negative=False, actor=None, warehouse=None, kept_lots=()):
    """``_deduct`` with the lots chosen per line: the order has one item per goods line, in the lines' order. A lot
    newly chosen may not be expired (``kept_lots``: ids an edited invoice already had, so an old choice stays)."""
    from apps.orders import lots
    goods = [line for line in lines if line.get("product")]
    choices = {item.pk: line["lot"] for item, line in zip(order.items.order_by("id"), goods, strict=False)
        if line.get("lot") is not None}
    try:
        for lot in choices.values():
            if lot.pk not in kept_lots:
                lots.check_fresh(lot)
        with lots.drawing(choices):
            _deduct(order, allow_negative=allow_negative, actor=actor, warehouse=warehouse)
    except lots.LotError as error:
        raise InvoiceError(str(error)) from None


@transaction.atomic
def create_sales_invoice(store, *, lines, buyer_name, issued_on=None, channel="manual",
        customer=None, company_name="", buyer_npwp="", phone="-", address="-", notes="",
        external_order_id="", discount=0, shipping=0, on_credit=False, due_date=None, actor=None,
        courier="", tracking_number="", partner=None, delivered_costs=None, sales_order=None,
        warehouse=None, number_series=None, rounding=0, cost_center=None, credit_check=False,
        prices_include_tax=False, salesperson=None, paid_to=None, early_pay_percent=None, early_pay_days=None,
        currency="", fx_rate=None, is_export=False):
    """Create the order, take its stock, and issue the invoice. Returns the invoice. Stock leaves
    the shelf with the invoice and the cost of those goods is booked with it, so the two cannot
    disagree; a shortage refuses the invoice (``StockShortage``).

    ``warehouse`` sells from that location only (an outlet or the register's branch): what another
    branch holds does not count, and stok minus, when allowed, is recorded at that location.
    Without it the store's locations are drawn in priority order, as before. ``number_series``
    ("POS") numbers the invoice from its own sequence instead of the INV series. ``rounding``
    (signed) is added to the total and booked to Pembulatan penjualan (4950): a register rounds what
    the buyer pays to whole rupiah. ``cost_center`` is the outlet the sale counts for.

    ``paid_to`` (a ``BankAccount``) is where a sale issued as paid was paid into ("Diterima di"): cash, a bank or an
    e-wallet; without it the payment goes to Kas (1100). A marketplace sale ignores it (the money is with 1300).

    ``salesperson`` (Penjual) is who the sale counts for; empty takes the customer's own (``Customer.salesperson``).

    ``early_pay_percent`` / ``early_pay_days`` are the "2/10" terms (``tax/early_pay.py``); left out (None) they come
    from the customer, typed 0 means none. They only describe a discount the buyer may take; nothing is booked.

    ``currency`` / ``fx_rate`` make a foreign-currency invoice (``tax/foreign_sales.py``): the prices, discount and
    ongkir are typed in that currency and converted at ``fx_rate`` (book currency per unit); the invoice keeps both.
    ``is_export`` is an export sale at PPN 0%.

    ``credit_check`` refuses a credit sale that takes the customer past ``Customer.credit_limit``
    (``tax/credit_limit.py``); only the invoice form asks for it, automatic flows never do.

    ``delivered_costs`` (``{product id: unit cost}``) means the goods already left on a surat jalan
    (tax/sales_orders.py): no stock is taken, the costs given are the HPP, and the invoice is marked
    ``from_deliveries`` so posting credits 1410 instead of Persediaan."""
    lines = clean_lines(lines)
    from . import foreign_sales
    currency = (currency or "").strip().upper()
    if currency and not foreign_sales.foreign(store, currency):
        currency = ""   # the book currency typed by name is no foreign sale
    if currency:
        try:
            foreign_sales.check_currency(currency)
            fx_rate = foreign_sales.parse_rate(fx_rate)
        except foreign_sales.FxError as error:
            raise InvoiceError(str(error)) from error
        if prices_include_tax:
            raise InvoiceError("Invoice mata uang asing diisi dengan harga sebelum PPN.")
        if Decimal(rounding or 0):
            raise InvoiceError("Invoice mata uang asing tidak memakai pembulatan.")
        lines, discount, shipping = foreign_sales.convert(lines, discount, shipping, fx_rate)
    from apps.orders.stock import StockError, check_warehouse
    try:
        check_warehouse(store, warehouse)
    except StockError as exc:
        raise InvoiceError(str(exc)) from exc
    issued_on = issued_on or timezone.localdate()
    check_amounts(lines, discount, shipping, issued_on, due_date if on_credit else None)
    cooked = _cook(store, lines, actor, warehouse) if delivered_costs is None else []
    short = False if delivered_costs is not None else _check_stock(store, lines, actor, warehouse)
    discount, shipping = Decimal(discount or 0), Decimal(shipping or 0)
    subtotal, tax, total = price_lines(lines, discount, shipping, store=store, is_pkp=False if is_export else None)
    rounding = Decimal(rounding or 0)
    if abs(rounding) >= 1000:
        raise InvoiceError("Pembulatan terlalu besar.")
    total += rounding
    if credit_check and on_credit:
        from .credit_limit import check
        check(customer, total)
    order = _build_order(store, lines=lines, buyer_name=buyer_name, issued_on=issued_on,
        channel=channel, customer=customer, phone=phone, address=address, notes=notes,
        external_order_id=external_order_id, discount=discount, shipping=shipping,
        status="pending" if on_credit else "paid", subtotal=subtotal, tax=tax, total=total,
        courier=courier, tracking_number=tracking_number, partner=partner)
    if cooked:
        from apps.kitchen.services import tie
        tie(cooked, order)
    if delivered_costs is None:
        _deduct_with_lots(order, lines, allow_negative=short, actor=actor, warehouse=warehouse)
    else:
        for item in order.items.all():
            item.unit_cost = delivered_costs.get((item.product_id, item.variant_id),
                delivered_costs.get(item.product_id))
            item.save(update_fields=["unit_cost"])
    if paid_to is not None and paid_to.store_id != store.pk:
        raise InvoiceError("Rekening penerima tidak ditemukan.")
    from .posting import paid_into
    with paid_into(None if on_credit else paid_to):
        invoice, _ = issue_invoice_for_order(order, issued_on=issued_on, notes=notes, number_series=number_series,
            rounding=rounding, cost_center=cost_center)
    _write_items(invoice, lines)  # keeps services and per-line discounts; the order has only goods
    from . import early_pay
    if early_pay_percent is None and early_pay_days is None and customer is not None:
        early_pay_percent, early_pay_days = customer.early_pay_percent, customer.early_pay_days
    percent, days = early_pay.clean_terms(early_pay_percent, early_pay_days)
    patch = {"buyer_name": _buyer_label(buyer_name, company_name), "warehouse": warehouse,
        "early_pay_percent": percent, "early_pay_days": days, "is_export": bool(is_export),
        "prices_include_tax": bool(prices_include_tax),
        "salesperson": salesperson or (customer.salesperson if customer is not None and customer.salesperson_id
            else None)}
    if delivered_costs is not None:
        patch.update(from_deliveries=True, sales_order=sales_order)
    if buyer_npwp:
        patch["buyer_npwp"] = buyer_npwp[:16]
    if on_credit and due_date:
        patch["due_date"] = due_date
    if currency:
        patch.update(currency=currency, fx_rate=fx_rate, foreign_total=foreign_sales.foreign_total(total, fx_rate))
        for item, line in zip(invoice.items.order_by("id"), lines, strict=True):
            item.foreign_unit_price = line["foreign_unit_price"]
            item.save(update_fields=["foreign_unit_price"])
    Invoice.objects.filter(pk=invoice.pk).update(**patch)
    invoice.refresh_from_db()
    if delivered_costs is not None:
        from .posting import repost_invoice
        repost_invoice(invoice, actor=actor)  # it was booked before it was flagged: book it against 1410
    return invoice


# ---------------------------------------------------------------------------
# Editing an issued invoice
# ---------------------------------------------------------------------------

def move_settled_payment(invoice, bank_account, *, actor=None):
    """Point a cash sale's own payment ("Lunas saat invoice diterbitkan") at another money account: its entry is
    reversed and booked again. Refused once that money was matched on a bank statement."""
    from apps.accounting.bank import is_matched
    from apps.accounting.ledger import live_entry, reverse_source

    from .posting import SETTLED_ON_ISSUE, method_for, post_invoice_payment
    payment = invoice.payments.filter(note=SETTLED_ON_ISSUE).first()
    if payment is None or bank_account is None or payment.bank_account_id == bank_account.pk:
        return False
    if bank_account.store_id != invoice.store_id:
        raise InvoiceError("Rekening penerima tidak ditemukan.")
    entry = live_entry(invoice.store, "invoice_payment", payment.pk)
    if entry and is_matched(entry=entry):
        raise InvoiceError("Pembayaran invoice ini sudah dicocokkan di rekonsiliasi bank, jadi rekening penerimanya "
            "tidak bisa diganti.")
    reverse_source(invoice.store, "invoice_payment", payment.pk, actor=actor,
        memo=f"Pindah rekening penerima {invoice.number}")
    payment.bank_account, payment.method = bank_account, method_for(bank_account)
    payment.save(update_fields=["bank_account", "method"])
    post_invoice_payment(payment, actor=actor)
    return True


def invoice_locks(invoice):
    """Why the amounts of an invoice can no longer be edited (empty: they can). Money that has
    moved or a document built on it is corrected with a credit note, never by rewriting."""
    from .posting import SETTLED_ON_ISSUE
    order, reasons = invoice.order, []
    if invoice.status == Invoice.STATUS_VOID:
        return ["invoice sudah dibatalkan"]
    if any(p.note != SETTLED_ON_ISSUE for p in invoice.payments.all()):
        reasons.append("sudah ada pembayaran")
    if invoice.credit_notes.exclude(status="void").exists():
        reasons.append("sudah ada nota kredit")
    if order.payment_transactions.filter(kind="payment", status="succeeded").exists():
        reasons.append("dibayar lewat gateway atau marketplace")
    if getattr(order, "channel_order", None):
        reasons.append("diimpor dari marketplace")
    if order.order_type == "opening":
        reasons.append("saldo awal dari pembukuan lama")
    elif order.order_type != "direct":
        reasons.append("pesanan mitra")
    if invoice.from_deliveries:
        reasons.append("dibuat dari surat jalan")
    if invoice.currency:
        reasons.append("invoice mata uang asing (batalkan dan terbitkan lagi untuk mengubah jumlahnya)")
    from .invoice_rules import LOCK_REASON, locked_on_issue
    if locked_on_issue(invoice):
        reasons.append(LOCK_REASON)
    return reasons


def _signature(lines):
    return sorted((line["product"].pk if line.get("product") else 0,
        line["variant"].pk if line.get("variant") else 0, int(line.get("unit_factor") or 1), line["description"],
        Decimal(line["qty"]).normalize(), Decimal(line["unit_price"]).normalize(),
        Decimal(line.get("discount") or 0).normalize(), line["lot"].pk if line.get("lot") else 0) for line in lines)


def invoice_lines(invoice):
    """An invoice's lines in the form the editor and the services use."""
    return [{"product": item.product, "variant": item.variant, "description": item.description, "qty": item.quantity,
        "unit_price": item.unit_price, "discount": item.discount, "unit": item.unit, "unit_factor": item.unit_factor,
        "note": item.note, "code": "" if item.product_id else item.sku, "foreign_unit_price": item.foreign_unit_price,
        "lot": item.lot} for item in invoice.items.select_related("product", "variant", "lot")]


@transaction.atomic
def update_sales_invoice(invoice, *, buyer_name, issued_on, due_date, notes, company_name="",
        buyer_npwp="", buyer_address="", phone="-", customer=None, external_order_id="",
        lines=None, discount=None, shipping=None, actor=None, credit_check=False, rounding=None,
        prices_include_tax=None):
    """Change an invoice. Buyer, dates and notes can always change; lines and amounts only while
    nothing was paid or credited on it. Changed goods give the old stock back, take the new,
    and rebook the sale and its cost.

    ``rounding`` is the leftover of prices re-typed with PPN in them (``from_inclusive``); lines priced
    before PPN come out exact and leave none. ``prices_include_tax`` records how the lines were typed."""
    from apps.accounting.ledger import reverse_source
    from apps.orders.inventory import return_order_inventory

    from .posting import SETTLED_ON_ISSUE, repost_invoice
    invoice = Invoice.objects.select_for_update().select_related("order").get(pk=invoice.pk)
    if invoice.status == Invoice.STATUS_VOID:
        raise InvoiceError("Invoice yang dibatalkan tidak bisa diubah.")
    order = invoice.order
    from .invoice_rules import locked_on_issue, refuse_identity_change
    final = locked_on_issue(invoice)
    if final:   # final once issued: date and the buyer's tax identity stay as issued
        refuse_identity_change(invoice, buyer_label=_buyer_label(buyer_name, company_name), buyer_npwp=buyer_npwp,
            buyer_address=buyer_address, issued_on=issued_on, customer=customer)
    amounts_changed = False
    if lines is not None:
        lines = clean_lines(lines)
        discount = Decimal(discount if discount is not None else invoice.discount)
        shipping = Decimal(shipping if shipping is not None else invoice.shipping)
        check_amounts(lines, discount, shipping)
        same = (_signature(lines) == _signature(invoice_lines(invoice))
            and discount == invoice.discount and shipping == invoice.shipping)
        if not same:
            locks = invoice_locks(invoice)
            if locks:
                raise InvoiceError("Jumlah invoice tidak bisa diubah karena " + ", ".join(locks)
                    + ". Koreksi lewat nota kredit.")
            amounts_changed = True
    if issued_on and due_date and due_date < issued_on:
        raise InvoiceError("Jatuh tempo tidak boleh sebelum tanggal invoice.")
    date_changed = issued_on != invoice.issued_on
    if amounts_changed or date_changed:
        from .invoice_rules import refuse_in_settled_masa
        refuse_in_settled_masa(invoice, invoice.issued_on, issued_on)   # the SPT was filed on these figures
        from apps.accounting.ledger import locked_through
        locked = locked_through(invoice.store)
        if locked and invoice.issued_on <= locked:   # its entries are in a closed period: never rebooked from here
            raise InvoiceError(f"Invoice ini ada di periode yang sudah ditutup (sampai {locked:%d/%m/%Y}): "
                "jumlah dan tanggalnya tidak bisa diubah. Koreksi lewat nota kredit.")
    settled = [p for p in invoice.payments.all() if p.note == SETTLED_ON_ISSUE]

    if lines is not None and not amounts_changed:
        _write_items(invoice, lines)  # unit, note and code are only presentation
    if amounts_changed:
        memo = f"Edit invoice {invoice.number}"
        return_order_inventory(order, actor=actor, reason=memo)  # the old goods come back first
        from apps.kitchen.services import tie, undo_for
        undo_for(order, actor=actor)   # and a dish cooked for it turns back into its ingredients
        warehouse = invoice.warehouse  # sold from one location: the edit takes the new goods from there too
        cooked = _cook(invoice.store, lines, actor, warehouse)
        short = _check_stock(invoice.store, lines, actor, warehouse)  # sees what the edit can use
        subtotal, tax, total = price_lines(lines, discount, shipping, store=invoice.store,
            is_pkp=invoice.seller_is_pkp)
        rounding = Decimal(rounding or 0)
        if abs(rounding) >= 1000:
            raise InvoiceError("Pembulatan terlalu besar.")
        total += rounding
        if credit_check and not settled:  # a credit invoice raised: the same limit as a new one
            from .credit_limit import check
            check(customer or order.customer, total, exclude=invoice)
        new_order = _build_order(invoice.store, lines=lines, buyer_name=buyer_name,
            issued_on=issued_on, channel=order.ab_shop_source or order.channel, customer=customer or order.customer,
            phone=phone, address=buyer_address, notes=notes,
            external_order_id=external_order_id or order.external_order_id, discount=discount,
            shipping=shipping, status=order.status if order.status in {"pending", "paid"} else "paid",
            subtotal=subtotal, tax=tax, total=total, partner=order.consignment_partner)
        tie(cooked, new_order)
        _deduct_with_lots(new_order, lines, allow_negative=short, actor=actor, warehouse=warehouse,
            kept_lots={item.lot_id for item in invoice.items.all() if item.lot_id})
        Order.objects.filter(pk=order.pk).update(status="cancelled")  # no signals for a swap
        OrderStatusEvent.objects.create(order=order, status="cancelled",
            note=f"Diganti pesanan {new_order.invoice_number} karena invoice {invoice.number} diedit")
        invoice.order = new_order
        invoice.subtotal, invoice.discount, invoice.shipping = subtotal, discount, shipping
        invoice.tax_base = max(subtotal - discount, ZERO)
        invoice.tax_rate = vat_for(invoice.store, invoice.tax_base, is_pkp=invoice.seller_is_pkp)[0]
        # Only the rounding of the new lines is kept: an earlier one would leave Pembulatan holding an
        # amount the new total no longer has.
        invoice.tax, invoice.total, invoice.other_charges, invoice.rounding = tax, total, ZERO, rounding
        _write_items(invoice, lines)
        order = new_order
    else:
        Order.objects.filter(pk=order.pk).update(customer_name=(order.customer_name if final else buyer_name)[:120],
            phone=(phone or "-")[:30], shipping_address=(order.shipping_address if final else buyer_address or "-")[:300],
            delivery_notes=notes[:300], external_order_id=external_order_id[:100],
            customer=customer or order.customer)

    if amounts_changed and prices_include_tax is not None:
        invoice.prices_include_tax = bool(prices_include_tax)
    invoice.issued_on, invoice.due_date, invoice.notes = issued_on, due_date, notes[:500]
    invoice.buyer_name = _buyer_label(buyer_name, company_name)
    invoice.buyer_address, invoice.buyer_npwp = buyer_address[:300], buyer_npwp[:16]
    invoice.save()
    if amounts_changed or date_changed:
        for payment in settled:  # a cash sale's automatic payment follows the invoice
            reverse_source(invoice.store, "invoice_payment", payment.pk, actor=actor,
                memo=f"Koreksi invoice {invoice.number}")
            payment.amount, payment.paid_on = invoice.total, issued_on
            payment.save(update_fields=["amount", "paid_on"])
        repost_invoice(invoice, actor=actor)
    return invoice
