"""Invoice drafts: the one invoice form, saved before it is issued.

A draft is only the form's fields. It has no number, takes no stock and books nothing, so it may hold
anything, even a half-typed line. Issuing it runs the form's own ``create_from_post`` (and through it
``create_sales_invoice``), so a draft is priced, checked and posted exactly like a typed invoice; the
draft is deleted in the same transaction, so issuing twice never makes two invoices.
"""
from decimal import Decimal, InvalidOperation

from django.db import transaction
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
    from .invoice_form_views import create_from_post  # the form's own reading of its fields
    made, failed = [], []
    for pk in drafts.order_by("created_at", "id").values_list("pk", flat=True):
        try:
            with transaction.atomic():
                draft = InvoiceDraft.objects.select_for_update().filter(store=store, pk=pk).first()
                if draft is None:   # issued or deleted meanwhile
                    continue
                invoice = create_from_post(store, as_post(draft), actor=actor, override=override)
                draft.delete()
        except (InvoiceError, LedgerError, InvalidOperation, ValueError) as error:
            InvoiceDraft.objects.filter(store=store, pk=pk).update(error=str(error)[:500] or "Isian tidak valid.")
            failed.append(pk)
        else:
            made.append(invoice)
    return made, failed


# ── Banyak invoice: several invoice cards on the one invoice page ─────────────────────────────────
# Each card posts its fields as ``c<k>-<field>`` (``c3-buyer_name``, ``c3-product[]``); ``card`` lists the
# keys in page order. Choices made once for the page (channel, warehouse, prices with PPN) are copied into
# every card, so each card reads exactly like one submitted invoice form.
SHARED = ("channel", "warehouse", "prices_include_tax")
LINE_FIELDS = ("product[]", "description[]", "qty[]", "unit_price[]", "line_discount[]")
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


def is_empty(fields):
    """A card nobody typed in: no buyer and no line."""
    lines = [v for name in ("product[]", "description[]") for v in fields.getlist(name) if v.strip()]
    return not (fields.get("buyer_name") or "").strip() and not fields.get("customer_id") and not lines


def card_data(fields, key, draft_id=""):
    """A card as the page's script draws it."""
    single = {name: fields.get(name, "") for name in ("customer_id", "buyer_name", "company_name", "buyer_npwp",
        "phone", "address", "issued_on", "payment_status", "due_date", "reference", "notes", "discount", "shipping")}
    columns = [fields.getlist(name) for name in LINE_FIELDS]
    count = max((len(c) for c in columns), default=0)
    lines = []
    for i in range(count):
        product, text, qty, price, discount = (c[i] if i < len(c) else "" for c in columns)
        if product.strip() or text.strip():
            lines.append({"product_id": product, "text": text, "qty": qty, "price": price, "discount": discount})
    return {**single, "key": str(key), "draft_id": str(draft_id or fields.get("draft_id", "")), "lines": lines}
