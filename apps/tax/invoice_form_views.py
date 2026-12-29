"""The one invoice form: new, edit and duplicate are the same page, and a customer can be added
to the CRM from inside it."""
import re
import uuid
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounting import idempotency
from apps.accounting.bank import parse_amount
from apps.accounting.ledger import LedgerError
from apps.catalog.models import (
    PriceListItem,
    Product,
    ProductUnit,
    ProductVariant,
    annotate_stock_shown,
    with_owed,
)
from apps.orders.models import Order
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.dates import parse_date
from apps.shops.models import AuditLog, Customer
from apps.shops.permissions import can, roles

from . import credit_limit, discount_limit, invoice_drafts, invoice_rules, salespeople
from .models import Invoice
from .sales import (
    clean_lines,
    create_sales_invoice,
    from_inclusive,
    invoice_lines,
    invoice_locks,
    line_net,
    move_settled_payment,
    update_sales_invoice,
)
from .services import InvoiceError, exclusive_price, normalize_npwp, vat_for

EDIT_ROLES = roles("sales.edit")
LOGIN = "/login/"
TERMS = [("0", "Lunas saat diterima"), ("7", "7 hari"), ("14", "14 hari"), ("30", "30 hari"),
    ("45", "45 hari"), ("60", "60 hari")]


AMOUNT = re.compile(r"^(?i:rp\.?)?\s*[-+]?[\d.,\s]+$")
LATEST_DAYS_AHEAD = 31
DEFAULT_TERMS_DAYS = 30   # a date further ahead is a typo (2027 for 2026) that would also take the next year's number


def _number(text, default=Decimal(0)):
    """A number typed in the form: 1.250.000, Rp 89.000, 89.000,50, 2. Anything else ("1e3", "12abc", which the bank
    statement reader would turn into 13 and 12) is refused with the text, never guessed."""
    text = str(text or "").strip()
    if not text:
        return default
    parsed = parse_amount(text) if AMOUNT.match(text) else None
    if parsed is None:
        raise InvoiceError(f"Angka tidak terbaca: “{text[:30]}”. Tulis angka saja, mis. 150.000.")
    return parsed


def _date(text, label):
    """A date from the form: 2026-12-31 (the date box) or 31/12/2026 typed. Empty is None; anything unreadable is
    refused rather than quietly becoming today."""
    text = str(text or "").strip()
    if not text:
        return None
    try:
        value = parse_date(text) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) else None
    except ValueError:  # 2026-13-45: the right shape, not a day
        value = None
    match = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", text)
    if value is None and match:
        import datetime
        try:
            value = datetime.date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
        except ValueError:
            value = None
    if value is None:
        raise InvoiceError(f"{label} tidak terbaca: “{text[:20]}”. Pilih tanggal dari kalender.")
    return value


def _plain(value):
    """An amount for a form box: whole rupiah as 89000, cents kept as 89000.50 (``.0f`` rounded them away, so an
    untouched edit of an imported invoice with cents changed its price, or was refused once paid)."""
    value = Decimal(value or 0)
    return f"{value:.0f}" if value == value.to_integral_value() else f"{value:.2f}"


def _open_period(store, issued_on):
    """A date the person chose must lie in an open period: the journal would otherwise move to the first open day
    and the invoice would say one month while the books say another."""
    from apps.accounting.ledger import locked_through
    locked = locked_through(store)
    if locked and issued_on <= locked:
        raise InvoiceError(f"Pembukuan sampai {locked:%d/%m/%Y} sudah ditutup: tanggal invoice harus setelahnya, "
            "atau buka kembali periodenya di Tutup buku.")


def _issue_date(post, store, default):
    issued_on = _date(post.get("issued_on"), "Tanggal invoice") or default
    if (issued_on - timezone.localdate()).days > LATEST_DAYS_AHEAD:
        raise InvoiceError(f"Tanggal invoice {issued_on:%d/%m/%Y} terlalu jauh ke depan. Periksa tahunnya.")
    return issued_on


def _dates(post, on_credit, customer, store=None):
    """Invoice date and due date, checked: not far in the future, in an open period, a credit sale gets a due date."""
    issued_on = _issue_date(post, store, timezone.localdate())
    if store is not None:
        _open_period(store, issued_on)
    due = _date(post.get("due_date"), "Jatuh tempo")
    if due is None and on_credit:
        from .pricing import due_date_for  # the customer's terms fill a due date left empty
        # Without the customer's terms a Tempo invoice is due in the usual 30 days: before, it had no due date at all and
        # could never become overdue (aging, reminders and credit hold all read it).
        due = due_date_for(customer, issued_on) or issued_on + timedelta(days=DEFAULT_TERMS_DAYS)
    return issued_on, due


def _customer(store, value):
    if not value:
        return None
    try:
        return Customer.objects.filter(store=store, pk=value).first()
    except (ValueError, ValidationError):
        return None


def _money_accounts(store):
    """Where a paid sale's money can land ("Diterima di"): the company's active cash, bank and e-wallet accounts."""
    from apps.accounting.models import BankAccount
    return list(BankAccount.objects.filter(store=store, is_active=True).select_related("account"))


def _paid_to(store, value):
    from apps.accounting.models import BankAccount
    if not str(value or "").isdigit():
        return None
    return BankAccount.objects.filter(store=store, is_active=True, pk=value).first()


def _partners(store):
    from apps.settlements.models import ConsignmentPartner
    return list(ConsignmentPartner.objects.filter(store=store, is_active=True).order_by("name"))


def _held_by_mitra(store):
    """``{mitra id: {catalog id: units}}`` a mitra holds on consignment: billing it here takes units from the warehouse,
    so the form says so when the mitra may mean the goods it already has."""
    from apps.settlements.models import ConsignmentStock
    held = {}
    for partner_id, product_id, variant_id, quantity in ConsignmentStock.objects.filter(store=store, quantity__gt=0
            ).values_list("partner_id", "product_id", "variant_id", "quantity"):
        row = held.setdefault(str(partner_id), {"url": reverse("mitra-invoice-new", args=[partner_id]), "items": {}})
        row["items"][f"v{variant_id}" if variant_id else str(product_id)] = quantity
    return held


def _partner(store, value):
    from apps.settlements.models import ConsignmentPartner
    try:
        return ConsignmentPartner.objects.filter(store=store, pk=value, is_active=True).first() if value else None
    except (ValueError, ValidationError):
        return None


def _post_lines(post, store):
    """The submitted rows. A row with a product id is stock; one without is a service or fee. A goods row left without
    a price takes what the picker would have filled (mitra price, the customer's price list, else the catalog price);
    a service row needs one typed."""
    from apps.catalog.units import factor as unit_factor
    from apps.orders.wholesale import quantity_prices
    from apps.settlements.pricing import partner_price

    from .pricing import customer_price
    partner = _partner(store, post.get("partner_id"))
    customer = _customer(store, post.get("customer_id"))
    count = len(post.getlist("product[]"))

    def column(name):
        values = post.getlist(name)
        return values + [""] * (count - len(values))
    lines = []
    for product_id, text, qty, price, discount, unit, note, code, lot_id in zip(
            column("product[]"), column("description[]"), column("qty[]"), column("unit_price[]"),
            column("line_discount[]"), column("unit[]"), column("note[]"), column("code[]"), column("lot[]"),
            strict=False):
        product, variant = _item(store, product_id)
        if not product and not text.strip():
            continue
        if not product:   # a SKU or barcode typed without picking it is that product, never a service without stock
            product, variant = _by_code(store, text)
            if product:
                text = ""
        if product and variant is None and product.variants.filter(is_active=True).exists():
            raise InvoiceError(f"{product.name} punya varian: pilih ukuran/warnanya (SKU varian), bukan produk induknya.")
        if not str(price or "").strip() and not product:
            raise InvoiceError(f"Isi harga “{text.strip()[:60]}” (tulis 0 bila memang gratis).")
        unit_price = _number(price)
        typed = bool(str(price or "").strip())
        if not typed and product and partner is not None:
            unit_price = partner_price(partner, product, variant) or unit_price  # the mitra's own price
        if not typed and product and not unit_price:
            listed = customer_price(customer, product, variant)
            unit_price = listed if listed is not None else (
                variant.price if variant is not None and variant.price is not None else product.price) or Decimal(0)
        lines.append({"product": product, "variant": variant, "description": text.strip(),
            "qty": _number(qty, Decimal(1)), "unit_price": unit_price,
            "discount": _number(discount), "unit": unit, "note": note, "code": code,
            "lot": _lot(store, product, lot_id), "unit_factor": unit_factor(product, unit),
            "_auto": bool(product) and not typed})
    if partner is None:
        quantity_prices(lines, lambda line: line["_auto"])
    for line in lines:      # a price filled here is per pcs; the line may be sold per dus
        if line.pop("_auto"):
            line["unit_price"] *= line["unit_factor"]
        del line["unit_factor"]
    return lines


def _lot(store, product, value):
    """The lot chosen on a goods line (``lot[]``), else ``None`` (drawn soonest expiry first). Whether it is the
    line's own item and still good is checked by ``sales.clean_lines``."""
    value = (value or "").strip()
    if not value or product is None:
        return None
    from apps.orders.models import StockLot
    lot = StockLot.objects.filter(store=store, pk=value if value.isdigit() else None).first()
    if lot is None:
        raise InvoiceError("Lot yang dipilih tidak ditemukan.")
    return lot


def _by_code(store, text):
    """``(product, variant)`` whose SKU or barcode is exactly ``text`` (any case), else ``(None, None)``."""
    code = (text or "").strip()
    if not code or " " in code or len(code) > 64:
        return None, None
    from django.db.models import Q
    variant = ProductVariant.objects.select_related("product").filter(Q(sku__iexact=code) | Q(barcode__iexact=code),
        product__store=store, is_active=True, product__is_active=True).first()
    if variant is not None:
        return variant.product, variant
    product = Product.objects.filter(Q(sku__iexact=code) | Q(barcode__iexact=code), store=store, is_active=True).first()
    return (product, None) if product is not None else (None, None)


def _item(store, value):
    """``(product, variant)`` of a posted ``product[]``: a product id, or ``v<id>`` for a size or colour."""
    value = (value or "").strip()
    if not value:
        return None, None
    if value.startswith("v"):
        variant = ProductVariant.objects.select_related("product").filter(product__store=store,
            pk=value[1:] if value[1:].isdigit() else None).first()
        if variant is None:
            raise InvoiceError("Varian produk tidak ditemukan.")
        return variant.product, variant
    return Product.objects.filter(store=store, pk=value).first(), None


def _rows(lines):
    """Lines as the template needs them to draw (and redraw after an error)."""
    return [{"product_id": (f"v{line['variant'].pk}" if line.get("variant") else line["product"].pk)
        if line.get("product") else "",
        "text": line["description"] if not line.get("product") else _label(line["product"], line.get("variant")),
        "qty": f"{Decimal(line['qty']).normalize():f}", "price": _plain(line["unit_price"]),
        "discount": _plain(line.get("discount")) if line.get("discount") else "",
        "net": _plain(line_net(line)), "unit": line.get("unit", ""), "note": line.get("note", ""),
        "code": line.get("code", ""), "lot": line["lot"].pk if line.get("lot") else "",
        "lot_code": _lot_text(line.get("lot"))} for line in lines]


def _lot_text(lot):
    """How a lot reads in the line's picker: "L2401 · exp 31/12/2026"."""
    if lot is None:
        return ""
    return f"{lot.code} · exp {lot.expiry_date:%d/%m/%Y}" if lot.expiry_date else lot.code


def _with_tax(store, amount):
    """A price before PPN as the seller typed it with PPN in: the whole rupiah that ``exclusive_price``
    brings back to the same figure (else the exact cents)."""
    amount = Decimal(amount or 0)
    if not amount or not store.tax_rate:
        return amount
    gross = amount * (100 + store.tax_rate) / 100
    whole = gross.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return whole if exclusive_price(store, whole) == amount else gross.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _typed_with_tax(store, lines, discount):
    """Lines and invoice discount of an invoice entered with "Harga sudah termasuk PPN", put back the
    way they were typed so the edit form shows the same figures."""
    lines = [{**line, "unit_price": _with_tax(store, line["unit_price"]),
        "discount": _with_tax(store, line.get("discount") or 0)} for line in lines]
    return lines, _with_tax(store, discount)


def _label(product, variant=None):
    """How a product (or one of its sizes) reads in the picker; the form matches typed text against it."""
    if variant is not None:
        return f"{variant.sku} — {product.name} / {variant.name}"
    return f"{product.sku} — {product.name}"


def _catalog(store):
    """Products for the picker. A product with variants is sold through its sizes or colours, each its own
    entry with its own stock; the parent stays in the list (``pick: False``) only so older lines still read."""
    from apps.settlements.models import PartnerProductPrice
    products = annotate_stock_shown(Product.objects.filter(store=store, is_active=True)
        ).prefetch_related("images", "wholesale_prices").order_by("name")[:3000]
    units = {}   # larger units (dus = 12 pcs): the form prices a line by the unit chosen
    for product_id, name, factor in ProductUnit.objects.filter(product__store=store, is_active=True).values_list(
            "product_id", "name", "factor"):
        units.setdefault(product_id, []).append({"name": name, "factor": factor})
    variants = {}
    for variant in with_owed(store, ProductVariant.objects.filter(product__store=store, product__is_active=True,
            is_active=True).select_related("group").order_by("product_id", "name")):
        variants.setdefault(variant.product_id, []).append(variant)
    variant_lists = {}
    for variant_id, list_id, price in PriceListItem.objects.filter(price_list__store=store,
            price_list__is_active=True, variant__isnull=False).values_list("variant_id", "price_list_id", "price"):
        variant_lists.setdefault(variant_id, {})[str(list_id)] = f"{price:.0f}"
    mitra = {}
    for product_id, partner_id, price in PartnerProductPrice.objects.filter(
            partner__store=store).values_list("product_id", "partner_id", "price"):
        mitra.setdefault(product_id, {})[str(partner_id)] = f"{price:.0f}"
    from apps.orders.wholesale import form_tiers

    from .pricing import price_map
    lists = price_map(store)
    lots = _open_lots(store)
    found = []
    for p in products:
        sizes = variants.get(p.pk, [])
        photos = list(p.images.all())
        photo = photos[0].image_url if photos else ""   # a size shows its varian's photo, else the product's
        found.append({"id": str(p.pk), "label": _label(p), "sku": p.sku, "name": p.name, "price": f"{p.price:.0f}",
            "base": p.base_unit or "pcs", "units": units.get(p.pk, []),
            "ab_price": f"{p.ab_shop_price:.0f}" if p.ab_shop_price is not None else "",
            "mitra": mitra.get(p.pk, {}), "lists": lists.get(p.pk, {}), "pick": not sizes,
            "pid": p.pk, "tiers": form_tiers(p),
            "stock": getattr(p, "stock_shown", None), "img": photo, "barcode": p.barcode or "",
            "lots": lots.get((p.pk, None), [])})
        for v in sizes:
            v.product = p   # known already: a size following its product's price asks nothing
            # the parent's list and mitra prices apply unless the variant has its own row
            found.append({"id": f"v{v.pk}", "label": _label(p, v), "sku": v.sku, "name": f"{p.name} / {v.name}",
                "price": f"{v.effective_price:.0f}", "ab_price": f"{v.effective_ab_shop_price:.0f}"
                if v.ab_shop_price is not None or p.ab_shop_price is not None else "",
                "mitra": mitra.get(p.pk, {}), "lists": {**lists.get(p.pk, {}), **variant_lists.get(v.pk, {})},
                "pid": p.pk, "tiers": form_tiers(p, v),
                "pick": True, "stock": v.available_shown, "barcode": v.barcode or "",
                "lots": lots.get((p.pk, v.pk), []),
                "img": (v.group.image.url if v.group_id and v.group.image else photo),
                "var": " · ".join(x for x in ((v.group.name if v.group_id else v.name), v.size if v.group_id else "") if x),
                "base_name": p.name})
    from apps.kitchen.services import can_make
    makes = can_make(store)   # a dish with a recipe sells from its ingredients
    for item in found if makes else ():
        size = int(item["id"][1:]) if item["id"].startswith("v") else None
        if (item["pid"], size) in makes:
            item["stock"] = (item["stock"] or 0) + makes[(item["pid"], size)]
    return found


def _open_lots(store):
    """``{(product id, variant id): [lot, …]}`` a line may be sold from: lots of tracked products still holding units
    and not expired, soonest expiry first (the order the system would draw them in)."""
    from apps.orders.models import StockLot
    today = timezone.localdate()
    found = {}
    for lot in StockLot.objects.filter(store=store, product__tracks_lots=True, product__is_active=True,
            quantity__gt=0).exclude(expiry_date__lt=today).order_by(
            F("expiry_date").asc(nulls_last=True), "received_on", "id"):
        found.setdefault((lot.product_id, lot.variant_id), []).append(
            {"id": lot.pk, "text": _lot_text(lot), "qty": lot.quantity})
    return found


def _initial(store, source, mode, prefill):
    """What the form starts with: the invoice being edited or copied, a customer, or nothing."""
    if source is not None:
        order = source.order
        buyer = source.buyer_name
        company = ""
        lines, discount = invoice_lines(source), source.discount
        if mode != "edit":   # a copy draws soonest expiry first again: the old lot may be sold out or expired
            lines = [{**line, "lot": None} for line in lines]
        shipping = source.shipping
        if source.prices_include_tax and source.seller_is_pkp:
            lines, discount = _typed_with_tax(store, lines, discount)
        if source.currency and source.fx_rate:   # a foreign invoice shows the buyer's own prices again
            rate = source.fx_rate
            back = lambda value: (Decimal(value or 0) / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            lines = [{**line, "unit_price": line["foreign_unit_price"] if line.get("foreign_unit_price") is not None
                else back(line["unit_price"]), "discount": back(line["discount"])} for line in lines]
            discount, shipping = back(discount), back(shipping)
        if " (" in buyer and buyer.endswith(")") and order.customer_id and (
                order.customer.company_name and buyer.startswith(order.customer.company_name)):
            company = order.customer.company_name
            buyer = order.customer_name
        return {"customer": order.customer, "buyer_name": buyer if mode == "edit" else
            (order.customer.name if order.customer else buyer), "company_name": company or
            (order.customer.company_name if order.customer else ""), "npwp": source.buyer_npwp,
            "phone": order.phone if order.phone != "-" else "", "address": source.buyer_address
            if source.buyer_address != "-" else "",
            "channel": (order.ab_shop_source or "manual") if order.channel == "abshop" else order.channel,
            "reference": order.external_order_id, "notes": source.notes,
            "courier": order.courier_code if mode == "edit" else "",
            "tracking_number": order.tracking_number if mode == "edit" else "",
            "partner_id": order.consignment_partner_id or "",
            "issued_on": source.issued_on if mode == "edit" else timezone.localdate(),
            "due_date": source.due_date if mode == "edit" else None,
            "discount": _plain(discount) if discount else "",
            "prices_include_tax": source.prices_include_tax,
            "shipping": _plain(shipping) if shipping else "",
            "currency": source.currency, "fx_rate": _plain(source.fx_rate) if source.fx_rate else "",
            "is_export": source.is_export,
            "on_credit": source.status != Invoice.STATUS_PAID if mode == "edit" else False,
            "warehouse": str(source.warehouse_id or ""),   # a copy sells from the same location
            "salesperson": str(source.salesperson_id or ""),
            "paid_to": str(getattr(_settled(source), "bank_account_id", "") or ""),   # where its money went
            "lines": _rows(lines)}
    return {"customer": prefill, "buyer_name": prefill.name if prefill else "",
        "company_name": prefill.company_name if prefill else "", "npwp": prefill.npwp if prefill else "",
        "phone": prefill.phone if prefill else "", "address": prefill.address if prefill else "",
        "channel": "manual", "reference": "", "notes": "", "issued_on": timezone.localdate(),
        "courier": "", "tracking_number": "", "partner_id": "", "due_date": None, "discount": "", "shipping": "", "on_credit": False, "lines": [],
        "salesperson": str(prefill.salesperson_id or "") if prefill else "", "paid_to": "",
        "currency": "", "fx_rate": "", "is_export": False}


@login_required(login_url=LOGIN)
def merchant_invoice_form(request, invoice_id=None, mode="new"):
    """New invoice, edit one, or duplicate one: the same page."""
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    source = get_object_or_404(Invoice.objects.select_related("order__customer"), pk=invoice_id,
        store=store) if invoice_id else None
    editing = mode == "edit"
    locks = invoice_locks(source) if editing else []
    if editing and source.status == Invoice.STATUS_VOID:
        messages.error(request, "Invoice yang dibatalkan tidak bisa diubah.")
        return redirect("merchant-invoice-detail", invoice_id=source.pk)
    if mode == "new" and (request.GET.get("banyak") or request.POST.get("multi")):
        return _multi(request, store)   # several invoice cards on this same page
    initial = _initial(store, source, mode, _customer(store, request.GET.get("customer")))
    draft = _draft(store, request.GET.get("draft")) if not editing else None
    if draft is not None and request.method != "POST":
        _from_post(store, invoice_drafts.as_post(draft), initial)
    if request.method == "POST" and request.POST.get("next") == "draft" and not editing:
        # A draft keeps whatever was typed, checked or not: no number, no stock, no journal.
        draft = invoice_drafts.save(store, request.POST, actor=request.user,
            draft=_draft(store, request.POST.get("draft_id")))
        messages.success(request, f"Draft invoice untuk {draft.buyer_name or 'pelanggan'} disimpan. "
            "Belum ada nomor, stok, atau jurnal sampai diterbitkan.")
        return redirect("merchant-invoice-new")
    if request.method == "POST":
        post = request.POST
        idem = "" if editing else post.get("idem", "")
        earlier = idempotency.claim(store, "invoice", idem)
        if earlier is not None:  # the same form was already submitted: do not invoice twice
            messages.info(request, "Invoice ini sudah dibuat.")
            return redirect("merchant-invoice-detail", invoice_id=earlier) if earlier else redirect("merchant-sales-invoices")
        customer = _customer(store, post.get("customer_id"))
        # A manager or finance may sell past the customer's credit limit; everyone else is held to it.
        override = post.get("credit_override") == "1" and can(request.user, store, "sales.credit")
        before = invoice_rules.snapshot(source) if editing else None   # the history names every field changed
        try:
            invoice = (_update_from_post(source, post, actor=request.user, locks=locks, override=override)
                if editing else create_from_post(store, post, actor=request.user, override=override))
        except invoice_rules.ApprovalNeeded as need:   # parked as a draft until someone else approves it
            idempotency.release(store, "invoice", idem)
            invoice_rules.submit_issue(store, post, actor=request.user, total=need.total)
            messages.info(request, "Invoice ini di atas batas persetujuan, jadi disimpan sebagai draft dan diajukan "
                "di menu Persetujuan. Invoice terbit (dengan nomor) setelah disetujui orang lain.")
            return redirect(reverse("merchant-invoice-new") + "#drafts")
        except (InvoiceError, LedgerError, InvalidOperation, ValueError) as error:
            idempotency.release(store, "invoice", idem)
            messages.error(request, f"Gagal: {error}" if str(error) else "Isian tidak valid.")
            _from_post(store, post, initial)
            draft = _draft(store, post.get("draft_id")) if not editing else None
        else:
            idempotency.finish(store, "invoice", idem, invoice.pk)
            if not editing:
                invoice_drafts.drop_for_form(store, _draft_pk(post.get("draft_id")), idem)
                if post.get("replaces"):   # Batalkan & terbitkan ulang: the voided invoice points to this one
                    invoice_rules.link_replacement(_replaced(store, post.get("replaces")), invoice, actor=request.user)
            if override and customer is not None:
                credit_limit.log_override(store, request.user, invoice, customer)
            AuditLog.objects.create(store=store, actor=request.user,
                action="invoice.updated" if editing else "invoice.created", object_type="Invoice",
                object_id=str(invoice.pk), details={"number": invoice.number,
                    "total": str(invoice.total), "mode": mode, **({"changes": invoice_rules.describe_changes(
                        before, invoice_rules.snapshot(invoice))} if editing else {})})
            messages.success(request, f"Invoice {invoice.number} {'diperbarui' if editing else 'dibuat'}.")
            if post.get("next") == "new" and not editing:
                return redirect("merchant-invoice-new")
            if post.get("next") == "send" and not editing:   # the saved invoice opens with the send window
                return redirect(reverse("merchant-invoice-detail", args=[invoice.pk]) + "?kirim=1")
            return redirect("merchant-invoice-detail", invoice_id=invoice.pk)
    vat_rate, _ = vat_for(store, Decimal(100), is_pkp=source.seller_is_pkp if editing else None)
    from apps.orders.deficits import may_sell_short
    return render(request, "merchant/invoice_form.html", _merchant_context(request, store,
        allow_minus=may_sell_short(store, request.user),
        mode=mode, source=source, locks=locks, initial=initial, terms=TERMS, vat_rate=vat_rate,
        final=editing and invoice_rules.locked_on_issue(source),
        replaces=source if mode == "duplicate" and source.status == Invoice.STATUS_VOID and not source.replaced_by_id
            and (request.GET.get("replaces") or request.POST.get("replaces")) == str(source.pk) else None,
        **_fx_choices(store),
        price_lists=__import__("apps.tax.pricing", fromlist=["lists_for_form"]).lists_for_form(store),
        channels=[c for c in Order.CHANNELS if c[0] not in {"pos", "abshop"}],
        catalog=_catalog(store), partners=_partners(store), mitra_held={} if editing else _held_by_mitra(store), idem_key=idempotency.new_key(),
        may_override_credit=can(request.user, store, "sales.credit"),
        discount_limit=discount_limit.shown(store.max_invoice_discount_pct)
            if store.max_invoice_discount_pct is not None else "",
        may_override_discount=can(request.user, store, discount_limit.PERMISSION),
        today=timezone.localdate().isoformat(), post=request.POST, warehouses=_warehouses(store, request.user),
        money_accounts=_money_accounts(store), settled_payment=_settled(source) if editing else None,
        salespeople=list(salespeople.active(store)),
        draft=draft, drafts=[] if editing else invoice_drafts.InvoiceDraft.objects.filter(store=store)
            .select_related("created_by")))


@transaction.atomic   # a customer made for a Tempo sale goes with a refused invoice
def create_from_post(store, post, *, actor, override=False, approved=False):
    """A new invoice from the form's fields (the page's POST, or a saved draft's). Raises like
    ``create_sales_invoice``; ``override`` lets a sale past the customer's credit limit through."""
    customer = _customer(store, post.get("customer_id"))
    lines = _post_lines(post, store)
    clean_lines(lines)
    on_credit = post.get("payment_status") == "credit"
    if on_credit and customer is None and store.lock_issued_invoices:   # piutang belongs to a customer
        customer = invoice_rules.customer_for_credit(store, name=post.get("buyer_name", ""),
            company_name=post.get("company_name", ""), phone=post.get("phone", ""),
            npwp=normalize_npwp(post.get("buyer_npwp", "")), address=post.get("address", ""), actor=actor)
    issued_on, due = _dates(post, on_credit, customer, store)
    backdated = invoice_rules.check_backdate(store, actor, issued_on)   # past the limit: only with say-so
    inclusive = post.get("prices_include_tax") == "1"
    discount, rounding = _number(post.get("discount")), Decimal(0)
    if inclusive:   # prices typed with PPN in them
        lines, discount, rounding = from_inclusive(store, lines, discount)
    over = discount_limit.check(store, actor, lines, discount)   # above the company's limit: only with say-so
    invoice = create_sales_invoice(store, lines=lines, address=post.get("address", "-"),
        channel=post.get("channel", "manual"), external_order_id=post.get("reference", ""),
        discount=discount, shipping=_number(post.get("shipping")), rounding=rounding,
        warehouse=_warehouse(store, post.get("warehouse"), actor), on_credit=on_credit, due_date=due, actor=actor,
        buyer_name=post.get("buyer_name", "").strip() or (customer.name if customer else "Pelanggan"),
        company_name=post.get("company_name", ""), buyer_npwp=normalize_npwp(post.get("buyer_npwp", "")),
        phone=post.get("phone", "-"), customer=customer, issued_on=issued_on, notes=post.get("notes", ""),
        courier=post.get("courier", ""), tracking_number=post.get("tracking_number", ""),
        partner=_partner(store, post.get("partner_id")), credit_check=not override, prices_include_tax=inclusive,
        salesperson=salespeople.find(store, post.get("salesperson")),
        currency=post.get("currency", ""), fx_rate=post.get("fx_rate"), is_export=post.get("is_export") == "1",
        early_pay_percent=_early(post, "early_pay_percent", customer), early_pay_days=_early(post, "early_pay_days", customer),
        paid_to=None if on_credit else _paid_to(store, post.get("paid_to")))
    if not approved:   # above the company's threshold: undone (number too) and parked for a second person
        invoice_rules.check_issue_approval(store, invoice, actor)
    if over is not None:
        discount_limit.log_override(store, actor, invoice, over)
    if backdated is not None:
        invoice_rules.log_backdate(store, actor, invoice, backdated)
    return invoice


def _fx_choices(store):
    from apps.accounting.views import _currency_choices
    return _currency_choices(store)


def _early(post, key, customer):
    """The typed "2/10" term; an empty box (or none on the form) leaves None, so the customer's own terms apply, and a
    typed 0 percent means no discount."""
    raw = (post.get(key) or "").strip()
    return _number(raw) if raw else None


@transaction.atomic
def _update_from_post(source, post, *, actor, locks, override=False):
    """Change an invoice from the form's fields; locked amounts are left as they are. One transaction: a refused
    account move or salesperson leaves the whole edit unsaved, never half of it."""
    store = source.store
    customer = _customer(store, post.get("customer_id"))
    lines = _post_lines(post, store) if not locks else None
    if lines is not None:
        clean_lines(lines)
    inclusive = post.get("prices_include_tax") == "1" and lines is not None
    discount, rounding = _number(post.get("discount")), Decimal(0)
    if inclusive:   # prices typed with PPN in them
        lines, discount, rounding = from_inclusive(store, lines, discount)
    over = None
    if lines is not None:   # refused only when the edit raises the discount past the limit and past what it had
        over = discount_limit.check(store, actor, lines, discount,
            before=discount_limit.percent(invoice_lines(source), source.discount))
    final = invoice_rules.locked_on_issue(source)
    # left empty: the invoice keeps its own date; a final invoice always does
    issued_on = source.issued_on if final else _issue_date(post, store, source.issued_on)
    backdated = None
    if issued_on != source.issued_on:
        _open_period(store, issued_on)
        backdated = invoice_rules.check_backdate(store, actor, issued_on)
    due_date = _date(post.get("due_date"), "Jatuh tempo")
    if due_date is None and source.status != Invoice.STATUS_PAID:   # still owed: it must be able to fall due
        due_date = source.due_date or issued_on + timedelta(days=DEFAULT_TERMS_DAYS)
    buyer = {"buyer_name": post.get("buyer_name", "").strip() or (customer.name if customer else "Pelanggan"),
        "company_name": post.get("company_name", ""), "buyer_npwp": normalize_npwp(post.get("buyer_npwp", "")),
        "customer": customer, "issued_on": issued_on, "buyer_address": post.get("address", "")}
    if final:   # final once issued: the page shows these read-only, kept as issued
        buyer = {"buyer_name": source.buyer_name, "company_name": "", "buyer_npwp": source.buyer_npwp, "customer": None,
            "issued_on": source.issued_on, "buyer_address": source.buyer_address}
    invoice = update_sales_invoice(source, **buyer, phone=post.get("phone", "-"), notes=post.get("notes", ""),
        due_date=due_date,
        external_order_id=post.get("reference", ""), lines=lines,
        discount=discount if lines is not None else None,
        shipping=_number(post.get("shipping")) if lines is not None else None,
        rounding=rounding, prices_include_tax=inclusive if lines is not None else None,
        actor=actor, credit_check=not override)
    if over is not None:
        discount_limit.log_override(store, actor, invoice, over)
    if backdated is not None:
        invoice_rules.log_backdate(store, actor, invoice, backdated)
    if post.get("paid_to"):   # a cash sale's money moved to the account it really went into
        move_settled_payment(invoice, _paid_to(store, post.get("paid_to")), actor=actor)
    if "salesperson" in post:   # attribution only: changes even after the amounts lock
        salespeople.assign(invoice, salespeople.find(store, post.get("salesperson")), actor=actor)
    Order.objects.filter(pk=invoice.order_id).update(
        courier_code=post.get("courier", "").strip().lower()[:40],
        tracking_number=post.get("tracking_number", "").strip()[:100])
    return invoice


def _replaced(store, value):
    """The voided invoice a new one is issued in place of (``?replaces=`` on the duplicate form), or None."""
    try:
        return Invoice.objects.filter(store=store, pk=uuid.UUID(str(value))).first()
    except (ValueError, TypeError):
        return None


def _settled(invoice):
    """The payment a cash sale got when it was issued, if any (its account can still be changed on the edit form)."""
    from .posting import SETTLED_ON_ISSUE
    return invoice.payments.filter(note=SETTLED_ON_ISSUE).select_related("bank_account").first() if invoice else None


def _from_post(store, post, initial):
    """Put typed fields back into the form: after a refusal, or when a draft is opened."""
    initial.update({"customer": _customer(store, post.get("customer_id")), "buyer_name": post.get("buyer_name", ""),
        "company_name": post.get("company_name", ""), "npwp": post.get("buyer_npwp", ""),
        "phone": post.get("phone", ""), "address": post.get("address", ""),
        "channel": post.get("channel", "manual"), "reference": post.get("reference", ""),
        "courier": post.get("courier", ""), "tracking_number": post.get("tracking_number", ""),
        "partner_id": post.get("partner_id", ""),
        "notes": post.get("notes", ""), "discount": post.get("discount", ""),
        "shipping": post.get("shipping", ""), "on_credit": post.get("payment_status") == "credit",
        "issued_on": _lenient_date(post.get("issued_on")) or initial.get("issued_on") or timezone.localdate(),
        "due_date": _lenient_date(post.get("due_date")),
        "prices_include_tax": post.get("prices_include_tax") == "1", "warehouse": post.get("warehouse", ""),
        "paid_to": post.get("paid_to", ""), "currency": post.get("currency", ""), "fx_rate": post.get("fx_rate", ""),
        "is_export": post.get("is_export") == "1",
        "salesperson": post.get("salesperson", "")})
    try:
        initial["lines"] = _rows(_post_lines(post, store))
    except (InvalidOperation, InvoiceError, ValueError):
        initial["lines"] = _raw_rows(store, post)   # the refused line too, as typed, so it can be corrected


def _raw_rows(store, post):
    """The posted lines exactly as typed, unchecked: what the form redraws when a line itself was refused (before,
    every typed line vanished and had to be entered again)."""
    count = len(post.getlist("product[]"))

    def column(name):
        values = post.getlist(name)
        return values + [""] * (count - len(values))
    rows = []
    for product_id, text, qty, price, discount, unit, note, code, lot in zip(
            column("product[]"), column("description[]"), column("qty[]"), column("unit_price[]"),
            column("line_discount[]"), column("unit[]"), column("note[]"), column("code[]"), column("lot[]"),
            strict=False):
        try:
            product, variant = _item(store, product_id)
        except InvoiceError:
            product, variant = None, None
        if not product and not text.strip():
            continue
        rows.append({"product_id": product_id if product else "",
            "text": _label(product, variant) if product else text.strip(), "qty": qty, "price": price,
            "discount": discount, "net": "", "unit": unit, "note": note, "code": code,
            "lot": lot if product else "", "lot_code": ""})
    return rows


def _lenient_date(text):
    try:
        return _date(text, "")
    except InvoiceError:
        return None


def _draft_pk(value):
    return int(value) if str(value or "").isdigit() else None


def _draft(store, value):
    pk = _draft_pk(value)
    return invoice_drafts.InvoiceDraft.objects.filter(store=store, pk=pk).first() if pk else None


def _log_made(store, user, made, override, mode):
    """Audit what a page of cards (or a set of drafts) made: invoices and, for returns, notas kredit."""
    for doc in made:
        if not isinstance(doc, Invoice):
            AuditLog.objects.create(store=store, actor=user, action="credit_note.created", object_type="CreditNote",
                object_id=str(doc.pk), details={"number": doc.number, "total": str(doc.total),
                    "invoice": doc.invoice.number, "mode": mode})
            continue
        if override and doc.order.customer_id:
            credit_limit.log_override(store, user, doc, doc.order.customer)
        AuditLog.objects.create(store=store, actor=user, action="invoice.created", object_type="Invoice",
            object_id=str(doc.pk), details={"number": doc.number, "total": str(doc.total), "mode": mode})


def _made_text(made):
    sales = [d.number for d in made if isinstance(d, Invoice)]
    notes = [d.number for d in made if not isinstance(d, Invoice)]
    parts = []
    if sales:
        parts.append(f"{len(sales)} invoice dibuat: " + ", ".join(sales[:6]) + ("…" if len(sales) > 6 else ""))
    if notes:
        parts.append(f"{len(notes)} retur dicatat (nota kredit " + ", ".join(notes[:6])
            + ("…" if len(notes) > 6 else "") + ")")
    return "; ".join(parts) + "."


@login_required(login_url=LOGIN)
def merchant_invoice_returnable(request):
    """For a return card: the customer's invoices (or those matching a number) with goods left to return."""
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    customer = _customer(store, request.GET.get("customer"))
    query = request.GET.get("q", "").strip()[:40]
    return JsonResponse({"invoices": invoice_drafts.returnable(store, customer=customer,
        query=query if len(query) >= 3 else "", invoice_id=request.GET.get("invoice", "").strip())})


def _multi(request, store):
    """Banyak invoice: invoice cards stacked on the invoice page. "Simpan semua" makes every card an invoice
    through ``create_from_post`` in one transaction (all or none, numbers too); "Simpan sebagai draft" keeps
    each card as an ``InvoiceDraft``. ``?draft=1,2`` opens drafts as cards."""
    cards, error_key, shared = [], "", request.POST
    if request.method == "POST":
        post = request.POST
        found = [(key, fields) for key, fields in invoice_drafts.split_cards(post)
            if not invoice_drafts.is_empty(fields)]
        if post.get("action") == "draft":
            saved = []
            for _key, fields in found:
                saved.append(invoice_drafts.save(store, fields, actor=request.user,
                    draft=_draft(store, fields.get("draft_id"))).pk)
            if not saved:
                messages.info(request, "Belum ada invoice yang diisi.")
                return redirect(reverse("merchant-invoice-new") + "?banyak=1")
            messages.success(request, f"{len(saved)} draft invoice disimpan. Belum ada nomor, stok, atau jurnal "
                "sampai diterbitkan.")
            return redirect(reverse("merchant-invoice-new") + "?banyak=1&draft=" + ",".join(map(str, saved)))
        idem = post.get("idem", "")
        earlier = idempotency.claim(store, "invoice_multi", idem)
        if earlier is not None:
            messages.info(request, "Invoice di halaman ini sudah dibuat.")
            return redirect("merchant-sales-invoices")
        override = post.get("credit_override") == "1" and can(request.user, store, "sales.credit")
        made = []
        try:
            if not found:
                raise InvoiceError("Belum ada invoice yang diisi.")
            with transaction.atomic():
                for number, (key, fields) in enumerate(found, 1):
                    try:
                        made.append(invoice_drafts.issue_fields(store, fields, actor=request.user,
                            override=override))
                    except (InvoiceError, LedgerError, InvalidOperation, ValueError) as error:
                        error_key = key
                        name = (fields.get("buyer_name") or "").strip()
                        kind = "Retur" if invoice_drafts.is_return(fields) else "Invoice"
                        raise InvoiceError(f"{kind} {number}{f' ({name})' if name else ''}: "
                            f"{error or 'isian tidak valid'}") from error
        except (InvoiceError, LedgerError) as error:
            idempotency.release(store, "invoice_multi", idem)
            messages.error(request, f"Belum ada yang dibuat. {error}")
            cards = [invoice_drafts.card_data(fields, key) for key, fields in invoice_drafts.split_cards(post)]
        else:
            idempotency.finish(store, "invoice_multi", idem, made[0].pk)
            draft_ids = [_draft_pk(fields.get("draft_id")) for _key, fields in found]
            invoice_drafts.InvoiceDraft.objects.filter(store=store, pk__in=[pk for pk in draft_ids if pk]).delete()
            _log_made(store, request.user, made, override, "multi")
            messages.success(request, _made_text(made))
            return redirect("merchant-sales-invoices")
    else:
        wanted = [pk for pk in map(_draft_pk, request.GET.get("draft", "").split(",")) if pk]
        drafts = {d.pk: d for d in invoice_drafts.InvoiceDraft.objects.filter(store=store, pk__in=wanted)}
        opened = [drafts[pk] for pk in wanted if pk in drafts]
        cards = [invoice_drafts.card_data(invoice_drafts.as_post(d), n, d.pk) for n, d in enumerate(opened, 1)]
        shared = invoice_drafts.as_post(opened[0]) if opened else {}   # page choices from the first draft
    vat_rate, _ = vat_for(store, Decimal(100))
    return render(request, "merchant/invoice_multi.html", _merchant_context(request, store,
        cards=cards, error_key=error_key, vat_rate=vat_rate, today=timezone.localdate().isoformat(),
        money_accounts=_money_accounts(store),
        catalog=_catalog(store), terms=TERMS, idem_key=idempotency.new_key(),
        price_lists=__import__("apps.tax.pricing", fromlist=["lists_for_form"]).lists_for_form(store),
        channels=[c for c in Order.CHANNELS if c[0] not in {"pos", "abshop"}], warehouses=_warehouses(store, request.user),
        shared={name: shared.get(name, "") for name in invoice_drafts.SHARED},
        may_override_credit=can(request.user, store, "sales.credit"), max_cards=invoice_drafts.MAX_CARDS,
        salespeople=list(salespeople.active(store)),
        banks=__import__("apps.accounting.bank", fromlist=["bank_accounts"]).bank_accounts(store),
        drafts=invoice_drafts.InvoiceDraft.objects.filter(store=store).select_related("created_by")))


@login_required(login_url=LOGIN)
@require_POST
def merchant_invoice_draft_autosave(request):
    """The invoice form saving itself while it is typed: JSON ``{"id", "saved"}``. A form without a buyer or a
    line is not kept; a draft that is gone (issued or deleted meanwhile) is never brought back."""
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    post = request.POST
    if invoice_drafts.is_empty(post):
        return JsonResponse({"id": post.get("draft_id", ""), "saved": ""})
    idem = post.get("idem", "")
    if idem and idempotency.IdempotencyKey.objects.filter(store=store, scope="invoice", key=idem[:64]).exists():
        return JsonResponse({"gone": True}, status=410)   # this form is being saved as an invoice
    draft = None
    if post.get("draft_id"):
        draft = _draft(store, post.get("draft_id"))
        if draft is None:
            return JsonResponse({"gone": True}, status=410)
    draft = invoice_drafts.save(store, post, actor=request.user, draft=draft, form_key=idem)
    return JsonResponse({"id": str(draft.pk), "saved": timezone.localtime(draft.updated_at).strftime("%H:%M")})


@login_required(login_url=LOGIN)
@require_POST
def merchant_invoice_drafts(request):
    """The draft list under the invoice form: issue the ticked drafts, or delete them."""
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    picked = invoice_drafts.InvoiceDraft.objects.filter(store=store,
        pk__in=[pk for pk in map(_draft_pk, request.POST.getlist("draft")) if pk])
    if request.POST.get("action") == "multi":   # open the ticked drafts together as cards
        ids = ",".join(str(pk) for pk in picked.order_by("created_at", "id").values_list("pk", flat=True))
        return redirect(reverse("merchant-invoice-new") + "?banyak=1" + (f"&draft={ids}" if ids else ""))
    if request.POST.get("action") == "delete":
        count = picked.count()
        picked.delete()
        messages.success(request, f"{count} draft dihapus.")
        return redirect("merchant-invoice-new")
    override = can(request.user, store, "sales.credit") and request.POST.get("credit_override") == "1"
    made, failed = invoice_drafts.issue(store, picked, actor=request.user, override=override)
    _log_made(store, request.user, made, override, "draft")
    if made:
        messages.success(request, _made_text(made))
    waiting = invoice_drafts.InvoiceDraft.objects.filter(store=store, pk__in=failed, error=invoice_rules.WAITING).count()
    if waiting:
        messages.info(request, f"{waiting} draft di atas batas persetujuan: diajukan di menu Persetujuan dan terbit "
            "setelah disetujui orang lain.")
    if len(failed) > waiting:
        messages.error(request, f"{len(failed) - waiting} draft belum bisa diterbitkan; alasannya tertulis di daftar "
            "draft.")
    if not made and not failed:
        messages.info(request, "Pilih draft yang akan diterbitkan.")
    return redirect("merchant-invoice-new")


def _warehouses(store, user=None):
    """Locations to sell from; the choice is offered only when there is more than one, or always to a person
    limited to some locations (they sell from theirs only)."""
    from apps.catalog.models import Warehouse
    from apps.shops import sites
    found = list(Warehouse.objects.filter(store=store, is_active=True).order_by("priority", "id"))
    if user is not None and sites.limited(user, store):
        return list(sites.warehouses(user, store, Warehouse.objects.filter(pk__in=[w.pk for w in found]))
            .order_by("priority", "id"))
    return found if len(found) > 1 else []


def _warehouse(store, value, actor=None):
    """The chosen location, or None: the store's locations in priority order. A person limited to some locations
    always sells from one of theirs (their only one when the form leaves it empty)."""
    from apps.shops import sites
    limited = actor is not None and sites.limited(actor, store)
    if not value and limited:
        value = sites.default_site(actor, store)
        if value is None:
            raise InvoiceError("Pilih lokasi penjualan (Jual dari gudang).")
    if not value:
        return None
    from apps.catalog.models import Warehouse
    found = Warehouse.objects.filter(store=store, is_active=True, pk=value).first() if str(value).isdigit() else None
    if found is None:
        raise InvoiceError("Gudang tidak ditemukan.")
    if limited and not sites.may(actor, store, found):
        raise InvoiceError("Lokasi itu di luar akses Anda.")
    return found


@login_required(login_url=LOGIN)
@require_POST
def merchant_customer_quick_add(request):
    """Add a customer to the CRM from inside the invoice form. Returns the customer as JSON; a
    phone number already on file returns that customer instead of a duplicate."""
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    name = request.POST.get("name", "").strip()[:120]
    if not name:
        return JsonResponse({"error": "Nama pelanggan wajib diisi."}, status=400)
    try:
        npwp = normalize_npwp(request.POST.get("npwp", ""))
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    phone = request.POST.get("phone", "").strip()[:30]
    existing = Customer.objects.filter(store=store, phone=phone).first() if phone else None
    customer, created = (existing, False) if existing else (Customer.objects.create(store=store,
        name=name, phone=phone, email=request.POST.get("email", "").strip()[:254],
        company_name=request.POST.get("company_name", "").strip()[:160], npwp=npwp,
        address=request.POST.get("address", "").strip(), status=Customer.STATUS_ACTIVE,
        source=Customer.SOURCE_INVOICE), True)
    if created:
        AuditLog.objects.create(store=store, actor=request.user, action="customer.created",
            object_type="Customer", object_id=str(customer.pk),
            details={"name": name, "from": "invoice form"})
    return JsonResponse({"created": created, "customer": {"id": str(customer.pk),
        "name": customer.name, "company_name": customer.company_name, "phone": customer.phone,
        "email": customer.email, "npwp": customer.npwp, "address": customer.address}})


@login_required(login_url=LOGIN)
def merchant_customer_last_prices(request):
    """JSON for the invoice form: what the chosen customer paid last for each item (``tax/last_prices.py``)."""
    from . import last_prices
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    return JsonResponse({"prices": last_prices.for_customer(store, _customer(store, request.GET.get("customer")))})
