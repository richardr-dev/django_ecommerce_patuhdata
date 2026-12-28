"""Back-office pages for credit notes, customer receipts and credit, quotes, and recurring
invoices."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Q, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.accounting import bank as bank_service
from apps.accounting import idempotency
from apps.accounting.ledger import LedgerError, entries_for
from apps.catalog.models import Product
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import listing
from apps.shops.audit import trail as audit_trail
from apps.shops.dates import parse_date
from apps.shops.models import AuditLog, Customer
from apps.shops.permissions import can, roles

from . import credit_notes, mailing, quotes, receipts, recurring, sharing
from .models import (
    CreditNote,
    CustomerReceipt,
    Invoice,
    InvoicePayment,
    Quote,
    RecurringInvoice,
)
from .pricing import lists_for_form
from .services import InvoiceError

LOGIN = "/login/"
VIEW_ROLES = roles("sales.view")
EDIT_ROLES = roles("sales.edit")


def _store(request, roles=VIEW_ROLES):
    store = _staff_store(request)
    _require_roles(request, store, roles)
    return store


def _can_edit(request, store):
    return store.owner_id == request.user.id or store.staff_members.filter(
        user=request.user, role__in=EDIT_ROLES).exists()


def _uuid_or_404(value):
    """A document id from the address; anything that is not a UUID is simply not found (not an error page)."""
    import uuid
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise Http404 from None


def _date(value, default=None):
    try:
        return parse_date(value or "") or default
    except ValueError:  # 2026-13-45: the right shape, not a day; read like any other unreadable date
        return default


def _amount(value):
    text = str(value or "").strip().replace(" ", "")
    if not text:
        return Decimal(0)
    parsed = bank_service.parse_amount(text)
    if parsed is None:
        raise InvalidOperation(value)
    return parsed


def _audit(request, store, action, obj, **details):
    AuditLog.objects.create(store=store, actor=request.user, action=action,
        object_type=type(obj).__name__, object_id=str(obj.pk), details=details)


def _customer(store, value):
    if not value:
        return None
    try:
        return Customer.objects.filter(store=store, pk=value).first()
    except (ValueError, ValidationError):  # malformed uuid from the query string
        return None


def _goods_items(store):
    """What the quote and sales order forms offer: products without variants, and each active variant as its own row
    (value ``v<id>``), so a size is ordered, delivered and invoiced as itself."""
    import json

    from apps.catalog.models import PriceListItem, Product, ProductVariant
    from apps.orders.wholesale import form_tiers

    from .pricing import price_map
    found, sizes = [], {}
    for variant in ProductVariant.objects.filter(product__store=store, product__is_active=True,
            is_active=True).order_by("name"):
        sizes.setdefault(variant.product_id, []).append(variant)
    # ``lists``: the price each active price list sets ({list id: "price"}; a size's own row before its product's),
    # so the form prices a line for the chosen customer as ``pricing.list_price`` does on the server.
    lists, own = price_map(store), {}
    for variant_id, list_id, price in PriceListItem.objects.filter(price_list__store=store,
            price_list__is_active=True, variant__isnull=False).values_list("variant_id", "price_list_id", "price"):
        own.setdefault(variant_id, {})[str(list_id)] = f"{price:.0f}"
    for product in Product.objects.filter(store=store, is_active=True).prefetch_related("wholesale_prices").order_by("name"):
        if product.pk not in sizes:
            found.append({"id": str(product.pk), "sku": product.sku, "name": product.name, "price": product.price,
                "lists": json.dumps(lists.get(product.pk, {})), "pid": product.pk, "tiers": json.dumps(form_tiers(product))})
        for v in sizes.get(product.pk, []):
            v.product = product
            found.append({"id": f"v{v.pk}", "sku": v.sku, "name": f"{product.name} / {v.name}",
                "price": v.effective_price, "lists": json.dumps({**lists.get(product.pk, {}), **own.get(v.pk, {})}),
                "pid": product.pk, "tiers": json.dumps(form_tiers(product, v))})
    return found


def _goods_lines(request, store, customer=None):
    """The submitted rows: ``product[]`` is a product id or ``v<id>`` for a variant. A row left without a price takes
    what the picker would have filled: the customer's price list, else the size's or product's catalog price (never
    Rp0 by accident; a typed 0 stays 0). Quotes and sales orders use it, the way the invoice form does."""
    from apps.orders.wholesale import quantity_prices

    from .invoice_form_views import _item
    from .pricing import customer_price
    lines = []
    for value, qty, price in zip(request.POST.getlist("product[]"), request.POST.getlist("qty[]"),
            request.POST.getlist("unit_price[]"), strict=False):
        if not value:
            continue
        product, variant = _item(store, value)
        quantity = int(Decimal(qty or 0))
        if product is None or quantity <= 0:
            continue
        typed = bool(str(price or "").strip())
        if typed:
            unit_price = _amount(price)
        else:
            listed = customer_price(customer, product, variant)
            unit_price = listed if listed is not None else (
                variant.price if variant is not None and variant.price is not None else product.price) or Decimal(0)
        lines.append({"product": product, "variant": variant, "qty": quantity, "unit_price": unit_price, "_auto": not typed})
    quantity_prices(lines, lambda line: line["_auto"])
    for line in lines:
        del line["_auto"]
    return lines


def _posted(request):
    """The submitted values with "" for anything missing, so a template can use one as the
    argument of a filter (``|default:post.name``) without failing on a first visit."""
    return defaultdict(str, request.POST.items())


def _banks(store):
    return bank_service.bank_accounts(store)


def _bank(store, value):
    if not value:
        return None
    return next((b for b in _banks(store) if str(b.pk) == str(value)), None)


# ---------------------------------------------------------------------------
# Nota kredit
# ---------------------------------------------------------------------------

@login_required(login_url=LOGIN)
def merchant_credit_notes(request):
    store = _store(request)
    notes = CreditNote.objects.filter(store=store).select_related("invoice")
    notes, lf = listing.narrow(request, notes, day="issued_on", search=("number", "buyer_name", "invoice__number"))
    live = notes.exclude(status=CreditNote.STATUS_VOID)
    totals = live.aggregate(total=Sum("total", default=0), tax=Sum("tax", default=0))
    page = listing.page(request, notes)
    return render(request, "merchant/credit_notes.html", _merchant_context(request, store,
        page=page, lf=lf, totals=totals, count=live.count(),
        can_edit=_can_edit(request, store)))


@login_required(login_url=LOGIN)
def merchant_credit_note_new(request):
    store = _store(request, EDIT_ROLES)
    invoice = get_object_or_404(Invoice.objects.select_related("order__customer"),
        pk=_uuid_or_404(request.GET.get("invoice") or request.POST.get("invoice")), store=store)
    rows = credit_notes.creditable(invoice)
    banks = _banks(store)
    if request.method == "POST":
        with idempotency.once(store, "credit_note", request.POST.get("idem")) as run:
            if run.repeat:
                messages.info(request, "Nota kredit ini sudah diterbitkan.")
                return redirect("merchant-credit-note-detail", run.earlier) if run.earlier else redirect(
                    "merchant-invoice-detail", invoice.pk)
            try:
                lines = []
                for row in rows:
                    key = str(row["item"].pk)
                    quantity = Decimal(request.POST.get(f"qty_{key}") or 0)
                    if quantity <= 0:
                        continue
                    lines.append({"item": row["item"], "quantity": quantity,
                        "unit_price": _amount(request.POST.get(f"price_{key}")
                            or row["item"].unit_price),
                        "restock": request.POST.get(f"restock_{key}") == "1"})
                extra_text, extra_amount = request.POST.get("extra_description", "").strip(), \
                    _amount(request.POST.get("extra_amount"))
                if extra_amount > 0:
                    lines.append({"item": None, "description": extra_text or "Koreksi harga",
                        "quantity": 1, "unit_price": extra_amount, "restock": False})
                note = credit_notes.create_credit_note(invoice, lines=lines,
                    issued_on=_date(request.POST.get("issued_on"), timezone.localdate()),
                    reason=request.POST.get("reason", "return"), notes=request.POST.get("notes", ""),
                    excess_action=request.POST.get("excess_action", "credit"),
                    bank_account=_bank(store, request.POST.get("bank_account")), actor=request.user)
            except (credit_notes.CreditNoteError, InvalidOperation, ValueError) as error:
                messages.error(request, f"Gagal: {error}" if str(error) else "Jumlah tidak valid.")
            else:
                run.finish(note.pk)
                _audit(request, store, "credit_note.created", note, total=str(note.total),
                    invoice=invoice.number)
                messages.success(request, f"Nota kredit {note.number} diterbitkan.")
                return redirect("merchant-credit-note-detail", note.pk)
    return render(request, "merchant/credit_note_new.html", _merchant_context(request, store,
        invoice=invoice, rows=rows, banks=banks, reasons=CreditNote.REASONS,
        today=timezone.localdate().isoformat(), post=request.POST,
        marketplace_channels=CreditNote.MARKETPLACE_CHANNELS,
        idem_key=request.POST.get("idem") or idempotency.new_key(),
        due=invoice.amount_due, taxed=bool(invoice.tax_rate)))


@login_required(login_url=LOGIN)
def merchant_credit_note_detail(request, note_id):
    store = _store(request)
    note = get_object_or_404(CreditNote.objects.select_related("invoice", "bank_account",
        "created_by"), pk=note_id, store=store)
    if request.method == "POST" and request.POST.get("action") == "void":
        _require_roles(request, store, EDIT_ROLES)
        try:
            credit_notes.void_credit_note(note, actor=request.user, reason=request.POST.get("reason", ""))
        except credit_notes.CreditNoteError as error:
            messages.error(request, str(error))
        else:
            _audit(request, store, "credit_note.voided", note, reason=request.POST.get("reason", "").strip()[:300])
            messages.success(request, "Nota kredit dibatalkan dan jurnalnya dibalik.")
        return redirect("merchant-credit-note-detail", note.pk)
    returns = list(note.return_requests.select_related("order_item"))
    journal = entries_for(store, [("credit_note", note.pk), ("credit_note_promo", note.pk)])
    from apps.accounting.ledger import REFUNDS, control_tie
    # Retur penjualan in the books must equal the note's subtotal (nothing once it is voided).
    ledger_tie = control_tie(journal, REFUNDS, 0 if note.status == CreditNote.STATUS_VOID else note.subtotal,
        label="Retur penjualan", document_label="nilai nota (sebelum PPN)")
    return render(request, "merchant/credit_note_detail.html", _merchant_context(request, store,
        note=note, items=note.items.all(), journal=journal, ledger_tie=ledger_tie, can_edit=_can_edit(request, store),
        audit=audit_trail(store, note), returns=returns, promo=any(r.condition == "promo" for r in returns),
        whatsapp=sharing.whatsapp_link(
            note.invoice.order.phone if can(request.user, store, "customers.contacts") else "", _credit_note_text(note, returns))))


def _credit_note_text(note, returns):
    """The WhatsApp message to the buyer: what came back and where the money went."""
    from apps.accounting.templatetags.books import rp
    lines = [f"Halo {note.buyer_name},", "",
        (f"Retur Anda sudah kami proses: nota kredit {note.number} untuk invoice {note.invoice.number}, "
            f"senilai {rp(note.total)}.")]
    for item in note.items.all():
        lines.append(f"- {item.description} × {item.quantity:g}")
    if note.applied:
        lines.append(f"{rp(note.applied)} mengurangi tagihan invoice.")
    if note.paid_out:
        lines.append({"credit": f"{rp(note.paid_out)} menjadi saldo kredit untuk belanja berikutnya.",
            "refund": f"{rp(note.paid_out)} kami kembalikan ke rekening Anda.",
            "platform": f"{rp(note.paid_out)} dikembalikan oleh marketplace."}.get(note.excess_action, ""))
    lines += ["", "Terima kasih."]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Terima pembayaran & kredit pelanggan
# ---------------------------------------------------------------------------

def _resolve_party(store, request):
    """(customer, buyer_name) chosen by ``?customer=<uuid>`` or ``?buyer=<name>``."""
    customer = _customer(store, request.GET.get("customer") or request.POST.get("customer"))
    name = customer.name if customer else (request.GET.get("buyer")
        or request.POST.get("buyer") or "").strip()
    return customer, name


def _registered_payer(store, request, buyer):
    """The registered customer behind a typed name. Their invoices hang on the customer, not on the name: without this
    the page showed none and the money became credit under a bare name while the invoice stayed open. A name that has
    open invoices of its own (a buyer never registered) is left as it is."""
    if receipts.open_invoices_for(store, None, buyer):
        return None
    found = list(Customer.objects.filter(store=store).filter(Q(name__iexact=buyer) | Q(company_name__iexact=buyer))[:2])
    if len(found) > 1 and request.method == "GET":
        messages.warning(request, f"Ada lebih dari satu pelanggan bernama {buyer}. Pilih dari daftar pelanggan.")
    return found[0] if len(found) == 1 else None


@login_required(login_url=LOGIN)
def merchant_receive_payment(request):
    """One payment, several invoices."""
    store = _store(request, EDIT_ROLES)
    customer, buyer = _resolve_party(store, request)
    if buyer and not customer:
        customer = _registered_payer(store, request, buyer)
        buyer = customer.name if customer else buyer
    invoices = receipts.open_invoices_for(store, customer, buyer) if (customer or buyer) else []
    if request.method == "POST" and (customer or buyer):
        with idempotency.once(store, "receipt", request.POST.get("idem")) as run:
            if run.repeat:
                messages.info(request, "Penerimaan ini sudah dicatat.")
                return redirect("merchant-receipt-detail", run.earlier) if run.earlier else redirect("merchant-receipts")
            try:
                by_id = {str(inv.pk): inv for inv in invoices}
                def _part(name):
                    value = request.POST.get(name, "").strip()
                    return _amount(value) if value else Decimal(0)
                allocations = [(inv, _part(f"alloc_{key}"), _part(f"pph_{key}")) for key, inv in by_id.items()]
                receipt = receipts.receive_payment(store, customer=customer, buyer_name=buyer,
                    date=_date(request.POST.get("date"), timezone.localdate()),
                    amount=_amount(request.POST.get("amount")),
                    method=request.POST.get("method", "transfer"),
                    reference=request.POST.get("reference", ""),
                    bank_account=_bank(store, request.POST.get("bank_account")),
                    note=request.POST.get("note", ""), allocations=allocations,
                    keep_rest=request.POST.get("keep_rest") == "1",
                    advance_vat=request.POST.get("advance_vat") == "1", actor=request.user)
            except (receipts.ReceiptError, LedgerError, InvalidOperation, ValueError) as error:
                messages.error(request, f"Gagal: {error}" if str(error) else "Jumlah tidak valid.")
            else:
                run.finish(receipt.pk)
                _audit(request, store, "receipt.created", receipt, amount=str(receipt.amount))
                messages.success(request, f"Penerimaan {receipt.number} dicatat.")
                return redirect("merchant-receipt-detail", receipt.pk)
    customers = Customer.objects.filter(store=store).order_by("name")[:500]
    return render(request, "merchant/receive_payment.html", _merchant_context(request, store,
        customer=customer, buyer=buyer, invoices=invoices, customers=customers, banks=_banks(store),
        methods=[m for m in InvoicePayment.METHOD_CHOICES if m[0] not in {"credit", "cod", "writeoff"}],
        credit=receipts.credit_balance(store, customer, buyer) if (customer or buyer) else 0,
        owed=sum((i.amount_due for i in invoices), Decimal(0)),
        today=timezone.localdate().isoformat(), post=request.POST,
        idem_key=request.POST.get("idem") or idempotency.new_key(),
        is_pkp=__import__("apps.tax.services", fromlist=["tax_profile"]).tax_profile(store).is_pkp,
        tax_rate=store.tax_rate))


@login_required(login_url=LOGIN)
def merchant_receipts(request):
    store = _store(request)
    rows, lf = listing.narrow(request, CustomerReceipt.objects.filter(store=store).select_related("bank_account"),
        day="date", search=("number", "buyer_name", "reference", "note"))
    page = listing.page(request, rows)
    return render(request, "merchant/receipts.html", _merchant_context(request, store,
        page=page, lf=lf, can_edit=_can_edit(request, store),
        total=rows.filter(voided=False).aggregate(t=Sum("amount", default=0))["t"]))


@login_required(login_url=LOGIN)
def merchant_receipt_detail(request, receipt_id):
    store = _store(request)
    receipt = get_object_or_404(CustomerReceipt.objects.select_related("bank_account",
        "created_by", "customer"), pk=receipt_id, store=store)
    if request.method == "POST" and request.POST.get("action") == "void":
        _require_roles(request, store, EDIT_ROLES)
        try:
            receipts.void_receipt(receipt, actor=request.user)
        except (receipts.ReceiptError, LedgerError) as error:
            messages.error(request, str(error))
        else:
            _audit(request, store, "receipt.voided", receipt)
            messages.success(request, "Penerimaan dibatalkan dan jurnalnya dibalik.")
        return redirect("merchant-receipt-detail", receipt.pk)
    if request.method == "POST" and request.POST.get("action") == "release":
        _require_roles(request, store, EDIT_ROLES)
        numbers = [p.invoice.number for p in receipt.allocations.select_related("invoice")]
        try:
            released = receipts.release_to_credit(receipt, actor=request.user)
        except (receipts.ReceiptError, LedgerError) as error:
            messages.error(request, str(error))
        else:
            _audit(request, store, "receipt.released_to_credit", receipt, amount=str(released),
                invoices=numbers)
            messages.success(request, "Alokasi dilepas: invoice dibuka lagi dan uangnya menjadi kredit "
                "pelanggan. Pakai kredit itu di invoice yang benar.")
        return redirect("merchant-receipt-detail", receipt.pk)
    allocations = list(receipt.allocations.select_related("invoice"))
    journal = entries_for(store, [("invoice_payment", p.pk) for p in allocations]
        + [("receipt_deposit", receipt.pk)])
    return render(request, "merchant/receipt_detail.html", _merchant_context(request, store,
        receipt=receipt, allocations=allocations, journal=journal,
        can_edit=_can_edit(request, store)))


@login_required(login_url=LOGIN)
def merchant_customer_credit(request):
    store = _store(request)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        customer, buyer = _resolve_party(store, request)
        with idempotency.once(store, "customer_credit", request.POST.get("idem")) as run:
            if run.repeat:
                messages.info(request, "Ini sudah dicatat.")
                return redirect("merchant-customer-credit")
            try:
                action = request.POST.get("action")
                if action == "refund":
                    receipts.refund_credit(store, customer, buyer, _amount(request.POST.get("amount")),
                        _date(request.POST.get("date"), timezone.localdate()),
                        bank_account=_bank(store, request.POST.get("bank_account")),
                        actor=request.user)
                    messages.success(request, "Kredit dikembalikan.")
                elif action == "apply":
                    invoice = get_object_or_404(Invoice, pk=request.POST.get("invoice"), store=store)
                    receipts.apply_credit(invoice, _amount(request.POST.get("amount")),
                        _date(request.POST.get("date"), timezone.localdate()), actor=request.user)
                    messages.success(request, f"Kredit dipakai untuk invoice {invoice.number}.")
                else:
                    raise Http404
            except (receipts.ReceiptError, LedgerError, InvalidOperation) as error:
                messages.error(request, f"Gagal: {error}" if str(error) else "Jumlah tidak valid.")
            else:
                run.finish(action)
        return redirect("merchant-customer-credit")
    rows = receipts.credit_balances(store)
    for row in rows:
        row["invoices"] = receipts.open_invoices_for(store, row["customer"], row["name"])
    return render(request, "merchant/customer_credit.html", _merchant_context(request, store,
        rows=rows, banks=_banks(store), total=sum((r["balance"] for r in rows), Decimal(0)),
        today=timezone.localdate().isoformat(), can_edit=_can_edit(request, store), idem_key=idempotency.new_key()))


# ---------------------------------------------------------------------------
# Penawaran
# ---------------------------------------------------------------------------

@login_required(login_url=LOGIN)
def merchant_quotes(request):
    store = _store(request)
    status = request.GET.get("status", "")
    rows = Quote.objects.filter(store=store)
    if status:
        rows = rows.filter(status=status)
    rows, lf = listing.narrow(request, rows, day="issued_on", search=("number", "buyer_name", "company_name"), keep=("status",))
    page = listing.page(request, rows)
    today = timezone.localdate()
    for quote in page:
        quote.expired = quotes.is_expired(quote, today)
    open_total = Quote.objects.filter(store=store, status__in=[Quote.STATUS_SENT,
        Quote.STATUS_ACCEPTED, Quote.STATUS_DRAFT]).aggregate(t=Sum("total", default=0))["t"]
    return render(request, "merchant/quotes.html", _merchant_context(request, store, page=page, lf=lf,
        status=status, statuses=Quote.STATUS_CHOICES, open_total=open_total,
        can_edit=_can_edit(request, store)))


def _doc_form_context(request, store, products=None, **extra):
    return _merchant_context(request, store,
        products=products if products is not None else Product.objects.filter(store=store, is_active=True).order_by("name"),
        customers=Customer.objects.filter(store=store).order_by("name")[:500],
        price_lists=lists_for_form(store),
        today=timezone.localdate().isoformat(), post=_posted(request), **extra)


@login_required(login_url=LOGIN)
def merchant_quote_edit(request, quote_id=None):
    store = _store(request, EDIT_ROLES)
    quote = get_object_or_404(Quote, pk=quote_id, store=store) if quote_id else None
    if quote and quote.status == Quote.STATUS_INVOICED:
        messages.error(request, "Penawaran yang sudah dijadikan invoice tidak bisa diubah.")
        return redirect("merchant-quote-detail", quote.pk)
    if request.method == "POST":
        try:
            customer = _customer(store, request.POST.get("customer_id"))
            valid_until = _date(request.POST.get("valid_until"))
            quote = quotes.save_quote(store, quote=quote, lines=_goods_lines(request, store, customer),
                buyer_name=request.POST.get("buyer_name") or (customer.name if customer else ""),
                customer=customer, issued_on=_date(request.POST.get("issued_on")),
                valid_until=valid_until, company_name=request.POST.get("company_name", ""),
                buyer_npwp=request.POST.get("buyer_npwp", ""), phone=request.POST.get("phone", ""),
                address=request.POST.get("address", ""), notes=request.POST.get("notes", ""),
                discount=_amount(request.POST.get("discount")),
                shipping=_amount(request.POST.get("shipping")), actor=request.user)
        except (quotes.QuoteError, InvoiceError, InvalidOperation, ValueError) as error:
            messages.error(request, f"Gagal: {error}" if str(error) else "Isian tidak valid.")
        else:
            _audit(request, store, "quote.saved", quote, total=str(quote.total))
            messages.success(request, f"Penawaran {quote.number} disimpan.")
            return redirect("merchant-quote-detail", quote.pk)
    prefill = _customer(store, request.GET.get("customer"))
    return render(request, "merchant/quote_form.html", _doc_form_context(request, store,
        quote=quote, prefill=prefill or defaultdict(str), kind="quote", products=_goods_items(store),
        items=quote.items.select_related("variant") if quote else []))


@login_required(login_url=LOGIN)
def merchant_quote_detail(request, quote_id):
    store = _store(request)
    quote = get_object_or_404(Quote.objects.select_related("invoice", "customer"), pk=quote_id,
        store=store)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        action = request.POST.get("action")
        try:
            if action == "convert":
                invoice = quotes.convert_to_invoice(quote,
                    on_credit=request.POST.get("paid") != "1",
                    due_days=int(request.POST.get("due_days") or 14), actor=request.user)
                _audit(request, store, "quote.invoiced", quote, invoice=invoice.number)
                messages.success(request, f"Invoice {invoice.number} dibuat dari penawaran.")
                return redirect("merchant-invoice-detail", invoice_id=invoice.id)
            if action in {"sent", "accepted", "declined", "draft"}:
                quotes.set_status(quote, action)
                messages.success(request, "Status penawaran diperbarui.")
        except (quotes.QuoteError, ValueError) as error:
            messages.error(request, str(error))
        return redirect("merchant-quote-detail", quote.pk)
    from . import sharing
    from .share_views import _whatsapp_account
    share_url = sharing.quote_public_url(request, quote)
    contacts = can(request.user, store, "customers.contacts")
    return render(request, "merchant/quote_detail.html", _merchant_context(request, store,
        quote=quote, items=quote.items.select_related("product"), audit=audit_trail(store, quote),
        expired=quotes.is_expired(quote), can_edit=_can_edit(request, store), share_url=share_url,
        wa_link=sharing.whatsapp_link(quote.phone if contacts else "", sharing.quote_message_text(quote, share_url)),
        wa_account=_whatsapp_account(store) is not None,
        buyer_email=quote.customer.email if quote.customer_id and contacts else "",
        idem_key=idempotency.new_key(), mail_text=mailing.quote_message(quote),
        mail_reply=mailing.reply_address(store, request.user)))


# ---------------------------------------------------------------------------
# Invoice berulang
# ---------------------------------------------------------------------------

@login_required(login_url=LOGIN)
def merchant_recurring(request):
    store = _store(request)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        item = get_object_or_404(RecurringInvoice, pk=request.POST.get("id"), store=store)
        action = request.POST.get("action")
        if action == "toggle":
            item.is_active = not item.is_active
            item.save(update_fields=["is_active"])
        elif action == "run":
            issued = recurring.run_one(item)
            messages.success(request, f"{len(issued)} invoice diterbitkan." if issued
                else "Belum ada invoice yang jatuh tempo.")
        return redirect("merchant-recurring")
    rows = list(RecurringInvoice.objects.filter(store=store).prefetch_related("items"))
    today = timezone.localdate()
    for row in rows:
        row.per_run = sum((item.quantity * item.unit_price for item in row.items.all()),
            Decimal(0)) - row.discount + row.shipping
        row.due = row.is_active and row.next_run <= today
    return render(request, "merchant/recurring.html", _merchant_context(request, store, rows=rows,
        can_edit=_can_edit(request, store)))


@login_required(login_url=LOGIN)
def merchant_recurring_edit(request, recurring_id=None):
    store = _store(request, EDIT_ROLES)
    template = get_object_or_404(RecurringInvoice, pk=recurring_id, store=store) \
        if recurring_id else None
    if request.method == "POST":
        try:
            customer = _customer(store, request.POST.get("customer_id"))
            template = recurring.save_recurring(store, recurring=template,
                name=request.POST.get("name", ""), lines=_goods_lines(request, store, customer),
                buyer_name=request.POST.get("buyer_name") or (customer.name if customer else ""),
                customer=customer, interval=request.POST.get("interval", "month"),
                next_run=_date(request.POST.get("next_run"), timezone.localdate()),
                end_date=_date(request.POST.get("end_date")),
                company_name=request.POST.get("company_name", ""),
                buyer_npwp=request.POST.get("buyer_npwp", ""), phone=request.POST.get("phone", ""),
                address=request.POST.get("address", ""), notes=request.POST.get("notes", ""),
                discount=_amount(request.POST.get("discount")),
                shipping=_amount(request.POST.get("shipping")),
                due_days=int(request.POST.get("due_days") or 14), actor=request.user)
        except (recurring.RecurringError, InvalidOperation, ValueError) as error:
            messages.error(request, f"Gagal: {error}" if str(error) else "Isian tidak valid.")
        else:
            _audit(request, store, "recurring.saved", template)
            messages.success(request, "Jadwal invoice berulang disimpan.")
            return redirect("merchant-recurring")
    prefill = _customer(store, request.GET.get("customer"))
    return render(request, "merchant/quote_form.html", _doc_form_context(request, store,
        quote=template, prefill=prefill or defaultdict(str), kind="recurring", intervals=RecurringInvoice.INTERVALS,
        products=_goods_items(store), items=template.items.select_related("variant") if template else []))



@login_required(login_url=LOGIN)
def merchant_delivery_note(request, invoice_id):
    """Surat jalan: what is in the parcel, to whom, with signature boxes. No prices."""
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops", "finance", "warehouse", "viewer"})
    invoice = get_object_or_404(Invoice.objects.select_related("order", "store"), pk=invoice_id,
        store=store)
    if invoice.status in {Invoice.STATUS_DRAFT, Invoice.STATUS_VOID}:
        raise Http404
    order = invoice.order
    return render(request, "tax/delivery_note.html", {"invoice": invoice, "order": order,
        "items": invoice.items.all(), "store": store, "today": timezone.localdate(),
        "may_see_contacts": can(request.user, store, "customers.contacts"),
        "address": (order.full_address if order.shipping_address not in {"", "-"} else
            invoice.buyer_address)})


# Who sets the company's look and address on buyer documents (the sidebar link uses the same set).
STYLE_ROLES = roles("invoice.style")


@login_required(login_url=LOGIN)
def merchant_invoice_style(request):
    """Tampilan invoice: the address, logo and footer on every document sent to a buyer."""
    from django import forms
    from django.core.files.uploadedfile import UploadedFile

    from . import branding
    from .models import TaxProfile

    store = _staff_store(request)
    _require_roles(request, store, STYLE_ROLES)
    profile, _created = TaxProfile.objects.get_or_create(store=store)

    class StyleForm(forms.ModelForm):
        class Meta:
            model = TaxProfile
            fields = ["address", "invoice_logo", "invoice_show_name", "invoice_footer"]
            widgets = {"invoice_footer": forms.Textarea(attrs={"rows": 4, "maxlength": 600}),
                "address": forms.Textarea(attrs={"rows": 3, "maxlength": 400})}

        def clean_invoice_logo(self):
            upload = self.cleaned_data.get("invoice_logo")
            if isinstance(upload, UploadedFile):  # a new file; a kept one was checked when saved
                branding.validate_logo(upload)
            return upload

    may_rules = can(request.user, store, "sales.rules")
    if request.method == "POST" and request.POST.get("action") == "rules":   # Aturan invoice (tax/invoice_rules.py)
        if not may_rules:
            raise Http404
        from .invoice_rules import set_backdate_days, set_lock
        from .services import InvoiceError
        try:
            set_backdate_days(store, request.POST.get("invoice_backdate_days"), actor=request.user)
        except InvoiceError as error:
            messages.error(request, str(error))
            return redirect(reverse("merchant-invoice-style") + "#aturan")
        on = set_lock(store, request.POST.get("lock_issued_invoices") == "1", actor=request.user)
        messages.success(request, "Aturan invoice disimpan. " + ("Invoice yang sudah terbit dikunci." if on else
            "Kunci invoice setelah terbit dimatikan: jumlah invoice yang belum dibayar bisa diubah lagi."))
        return redirect(reverse("merchant-invoice-style") + "#aturan")
    form = StyleForm(request.POST or None, request.FILES or None, instance=profile)
    if request.method == "POST":
        if form.is_valid():
            form.save()
            _audit(request, store, "invoice_style.updated", profile)
            messages.success(request, "Tampilan invoice disimpan. Semua invoice, surat tagihan, dan "
                "surat jalan memakai tampilan ini.")
            return redirect("merchant-invoice-style")
        messages.error(request, "Tampilan belum disimpan: periksa isian yang bertanda merah.")
    return render(request, "merchant/invoice_style.html", _merchant_context(request, store,
        form=form, brand=branding.brand(store), store_logo=bool(store.logo), may_rules=may_rules))
