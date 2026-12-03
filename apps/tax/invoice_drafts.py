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

__all__ = ["InvoiceDraft", "as_post", "issue", "save"]

# Form fields that belong to one page view, not to the invoice.
SKIP = {"csrfmiddlewaretoken", "idem", "next", "draft_id", "credit_override"}


def _amount(text):
    try:
        return parse_amount(str(text or "").strip()) or Decimal(0)
    except (InvalidOperation, ValueError):
        return Decimal(0)


def save(store, post, *, actor=None, draft=None):
    """Keep the posted form as a draft (a new one, or ``draft`` updated). Nothing is checked."""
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
