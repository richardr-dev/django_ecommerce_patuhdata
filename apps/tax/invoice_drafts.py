"""Invoice drafts: the one invoice form, saved before it is issued.

A draft is only the form's fields. It has no number, takes no stock and books nothing, so it may hold
anything, even a half-typed line. Issuing it runs the form's own ``create_from_post`` (and through it
``create_sales_invoice``), so a draft is priced, checked and posted exactly like a typed invoice; the
draft is deleted in the same transaction, so issuing twice never makes two invoices.
"""
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from django.utils.datastructures import MultiValueDict
from django.utils.dateparse import parse_date

from apps.accounting.bank import parse_amount
from apps.accounting.ledger import LedgerError

from .models import InvoiceDraft
from .services import InvoiceError

__all__ = ["InvoiceDraft", "as_post", "drop_for_form", "issue", "save"]


def drop_for_form(store, draft_id=None, form_key=""):
    """The invoice was made: remove the draft it came from and any autosave of the same form."""
    from django.db.models import Q
    match = Q(pk=draft_id) if draft_id else Q()
    if form_key:
        match |= Q(form_key=form_key[:64])
    if match:
        InvoiceDraft.objects.filter(match, store=store).delete()

# Form fields that belong to one page view, not to the invoice.
SKIP = {"csrfmiddlewaretoken", "idem", "next", "draft_id", "credit_override"}


def _amount(text):
    try:
        return parse_amount(str(text or "").strip()) or Decimal(0)
    except (InvalidOperation, ValueError):
        return Decimal(0)


def save(store, post, *, actor=None, draft=None, form_key=""):
    """Keep the posted form as a draft (a new one, or ``draft`` updated). Nothing is checked. ``form_key`` is
    the invoice form's idem key, so the invoice made from that form also removes a draft saved in flight."""
    data = {key: [str(v) for v in post.getlist(key)] for key in post if key not in SKIP}
    products, texts = post.getlist("product[]"), post.getlist("description[]")
    qtys, prices, discounts = post.getlist("qty[]"), post.getlist("unit_price[]"), post.getlist("line_discount[]")
    count, subtotal = 0, Decimal(0)
    if is_return(post):   # what comes back, valued as the invoice sold it
        count, subtotal = _return_preview(store, post)
        products = texts = []
    for i in range(max(len(products), len(texts))):
        product = products[i] if i < len(products) else ""
        text = texts[i] if i < len(texts) else ""
        if not product.strip() and not text.strip():
            continue
        count += 1
        qty = _amount(qtys[i] if i < len(qtys) else "") or Decimal(1)
        price = _amount(prices[i] if i < len(prices) else "")
        discount = _amount(discounts[i] if i < len(discounts) else "")
        subtotal += max(qty * price - discount, Decimal(0))
    fields = {"data": data, "buyer_name": (post.get("buyer_name") or "").strip()[:160],
        "issued_on": parse_date(post.get("issued_on") or ""), "line_count": count, "subtotal": subtotal,
        "error": ""}
    if form_key:
        fields["form_key"] = form_key[:64]
    if draft is None:
        return InvoiceDraft.objects.create(store=store, created_by=actor, **fields)
    for name, value in fields.items():
        setattr(draft, name, value)
    draft.save()
    return draft


def as_post(draft):
    """The draft's fields in the shape of ``request.POST``."""
    return MultiValueDict({key: list(values) for key, values in (draft.data or {}).items()})


def issue(store, drafts, *, actor, override=False):
    """Issue each draft as its own invoice, oldest first. ``(made, failed)``: an invoice that is refused
    (stock, credit limit, closed period, a bad line) leaves its draft in place with the reason, and the
    others still go through."""
    from .invoice_rules import ApprovalNeeded, ask_for_draft
    made, failed = [], []
    for pk in drafts.order_by("created_at", "id").values_list("pk", flat=True):
        try:
            with transaction.atomic():
                draft = InvoiceDraft.objects.select_for_update().filter(store=store, pk=pk).first()
                if draft is None:   # issued or deleted meanwhile
                    continue
                invoice = issue_fields(store, as_post(draft), actor=actor, override=override)
                draft.delete()
        except ApprovalNeeded as need:   # above the threshold: this draft is asked for, the others go on
            ask_for_draft(store, InvoiceDraft.objects.get(store=store, pk=pk), actor=actor, total=need.total)
            failed.append(pk)
        except (InvoiceError, LedgerError, InvalidOperation, ValueError) as error:   # CreditNoteError too
            InvoiceDraft.objects.filter(store=store, pk=pk).update(error=str(error)[:500] or "Isian tidak valid.")
            failed.append(pk)
        else:
            made.append(invoice)
    return made, failed


# ── Banyak invoice: several invoice cards on the one invoice page ─────────────────────────────────
# Each card posts its fields as ``c<k>-<field>`` (``c3-buyer_name``, ``c3-product[]``); ``card`` lists the
# keys in page order. Choices made once for the page (channel, warehouse, prices with PPN) are copied into
# every card, so each card reads exactly like one submitted invoice form.
SHARED = ("channel", "warehouse", "prices_include_tax", "paid_to")   # paid_to: "Diterima di" for Lunas cards
LINE_FIELDS = ("product[]", "description[]", "qty[]", "unit_price[]", "line_discount[]")
RETURN = "return"       # a card's ``type``: a sale (default) or goods coming back (a nota kredit)
RETURN_FIELDS = ("ret_item[]", "ret_qty[]", "ret_restock[]")
MAX_CARDS = 50


def split_cards(post):
    """``[(key, fields)]`` in page order, each ``fields`` shaped like ``request.POST`` of the one form."""
    keys = [k for k in dict.fromkeys(post.getlist("card")) if k.isdigit()][:MAX_CARDS]
    cards = []
    for key in keys:
        prefix = f"c{key}-"
        fields = MultiValueDict()
        for name in post:
            if name.startswith(prefix):
                fields.setlist(name[len(prefix):], post.getlist(name))
        for name in SHARED:
            if post.get(name):
                fields.setlist(name, [post.get(name)])
        cards.append((key, fields))
    return cards


def is_return(fields):
    return fields.get("type") == RETURN


def is_empty(fields):
    """A card nobody typed in: no buyer and no line (a return card: no buyer and no invoice chosen)."""
    if is_return(fields):
        return not (fields.get("buyer_name") or "").strip() and not fields.get("customer_id") \
            and not fields.get("invoice_id")
    lines = [v for name in ("product[]", "description[]") for v in fields.getlist(name) if v.strip()]
    return not (fields.get("buyer_name") or "").strip() and not fields.get("customer_id") and not lines


def card_data(fields, key, draft_id=""):
    """A card as the page's script draws it."""
    single = {name: fields.get(name, "") for name in ("customer_id", "buyer_name", "company_name", "buyer_npwp",
        "phone", "address", "issued_on", "payment_status", "due_date", "reference", "notes", "discount", "shipping",
        "salesperson")}
    columns = [fields.getlist(name) for name in LINE_FIELDS]
    count = max((len(c) for c in columns), default=0)
    lines = []
    for i in range(count):
        product, text, qty, price, discount = (c[i] if i < len(c) else "" for c in columns)
        if product.strip() or text.strip():
            lines.append({"product_id": product, "text": text, "qty": qty, "price": price, "discount": discount})
    returns = [{"item": item, "qty": qty, "restock": restock} for item, qty, restock in
        zip(*(fields.getlist(name) for name in RETURN_FIELDS), strict=False)]
    return {**single, "key": str(key), "draft_id": str(draft_id or fields.get("draft_id", "")), "lines": lines,
        "type": fields.get("type", ""), "invoice_id": fields.get("invoice_id", ""), "refund": fields.get("refund", ""),
        "ret_notes": fields.get("ret_notes", ""),
        "returns": returns}


# ── Retur barang: a card that records goods coming back on an earlier invoice ─────────────────────────
def _is_uuid(value):
    import uuid
    try:
        uuid.UUID(str(value or ""))
    except ValueError:
        return False
    return True


def unit_credit(item):
    """What one unit of an invoice line is credited at: what the buyer was charged, after its own discount."""
    qty = Decimal(item.quantity)
    if not qty:
        return Decimal(0)
    net = qty * Decimal(item.unit_price) - Decimal(item.discount or 0)
    return (net / qty).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def returnable(store, *, customer=None, query="", invoice_id="", limit=20):
    """Invoices goods can come back on, newest first, each with its goods lines and what is left to return:
    one invoice (``invoice_id``), the customer's (``customer``) or those whose number contains ``query``."""
    from .credit_notes import creditable
    from .models import Invoice
    found = Invoice.objects.filter(store=store).exclude(status__in=(Invoice.STATUS_DRAFT, Invoice.STATUS_VOID)) \
        .exclude(order__order_type="opening").select_related("order")
    if invoice_id:
        if not _is_uuid(invoice_id):
            return []
        found = found.filter(pk=invoice_id)
    elif customer is not None:
        found = found.filter(order__customer=customer)
    elif query:
        found = found.filter(number__icontains=query)
    else:
        return []
    out = []
    for invoice in found.order_by("-issued_on", "-created_at")[:limit * 3]:
        lines = [{"item": str(row["item"].pk), "name": row["item"].description, "sku": row["item"].sku,
            "unit": row["item"].unit or "", "sold": f"{row['item'].quantity.normalize():f}",
            "left": f"{row['left'].normalize():f}", "price": f"{unit_credit(row['item']):.2f}"}
            for row in creditable(invoice) if row["item"].product_id]
        if lines:
            out.append({"id": str(invoice.pk), "number": invoice.number, "date": invoice.issued_on.isoformat(),
                "buyer": invoice.buyer_name, "tax_rate": f"{invoice.tax_rate or 0}", "lines": lines})
        if len(out) >= limit:
            break
    return out


def _return_lines(invoice, fields):
    lines = []
    items = {str(item.pk): item for item in invoice.items.all()}
    for item_id, qty, restock in zip(*(fields.getlist(name) for name in RETURN_FIELDS), strict=False):
        amount = parse_amount(qty) if (qty or "").strip() else None
        if not amount or amount <= 0:
            continue
        item = items.get(str(item_id))
        if item is None:
            raise InvoiceError("Baris retur bukan milik invoice yang dipilih.")
        lines.append({"item": item, "quantity": amount, "unit_price": unit_credit(item), "restock": restock != "0"})
    return lines


def _return_preview(store, fields):
    """``(lines, value before PPN)`` of a return card, for the draft list. Unchecked."""
    from .models import Invoice
    pk = fields.get("invoice_id") or ""
    invoice = Invoice.objects.filter(store=store, pk=pk).first() if _is_uuid(pk) else None
    if invoice is None:
        return 0, Decimal(0)
    try:
        lines = _return_lines(invoice, fields)
    except (InvoiceError, InvalidOperation, ValueError):
        return 0, Decimal(0)
    return len(lines), sum((Decimal(line["quantity"]) * line["unit_price"] for line in lines), Decimal(0))


def create_return(store, fields, *, actor):
    """A return card becomes a nota kredit on the invoice it names (``create_credit_note``): good goods back on
    the shelf and in Persediaan, damaged ones stay out. The money is taken off what the buyer still owes; the
    rest stays as customer credit, or is paid back from the account named in ``refund``."""
    from apps.accounting.bank import bank_accounts

    from .credit_notes import create_credit_note
    from .invoice_form_views import _warehouse
    from .models import CreditNote, Invoice
    invoice = Invoice.objects.filter(store=store, pk=fields.get("invoice_id")).first() \
        if _is_uuid(fields.get("invoice_id")) else None
    if invoice is None:
        raise InvoiceError("Pilih invoice yang barangnya diretur.")
    lines = _return_lines(invoice, fields)
    if not lines:
        raise InvoiceError("Isi jumlah barang yang diretur.")
    refund, bank = fields.get("refund") or "credit", None
    if refund != "credit":
        bank = next((b for b in bank_accounts(store) if str(b.pk) == refund), None)
        if bank is None:
            raise InvoiceError("Rekening untuk mengembalikan uang tidak ditemukan.")
    return create_credit_note(invoice, lines=lines,
        issued_on=parse_date(fields.get("issued_on") or "") or timezone.localdate(), reason="return",
        notes=(fields.get("ret_notes") or "Retur barang")[:500], actor=actor,
        excess_action=CreditNote.EXCESS_REFUND if bank else CreditNote.EXCESS_CREDIT, bank_account=bank,
        warehouse=_warehouse(store, fields.get("warehouse")))


def issue_fields(store, fields, *, actor, override=False):
    """One card or draft: an invoice through the form's own ``create_from_post``, or a nota kredit for a return."""
    if is_return(fields):
        return create_return(store, fields, actor=actor)
    from .invoice_form_views import create_from_post  # the form's own reading of its fields
    return create_from_post(store, fields, actor=actor, override=override)
