"""Batas diskon invoice: the most a sale may be discounted without a manager's say-so.

``Store.max_invoice_discount_pct`` (empty = no limit) caps the invoice's discount: its line discounts plus the invoice
discount, as a percent of the lines before discount (qty x price). Someone holding ``sales.discount_override``
(admin, manager) may go above it; the invoice then records it in its history (``invoice.discount_override``). The
invoice form, Banyak invoice and drafts check it (``invoice_form_views.create_from_post`` / ``_update_from_post``);
imports, marketplace orders, recurring invoices and POS never do (POS has its own outlet limit). An edit is refused
only when it raises the discount above the limit and above what the invoice already had."""
from decimal import ROUND_HALF_UP, Decimal

from apps.shops.audit import log as audit_log
from apps.shops.permissions import can

from .services import InvoiceError

PERMISSION = "sales.discount_override"


def percent(lines, discount=0):
    """The discount as a percent of the lines before discount, to the hundredth (0 for lines worth nothing)."""
    gross = sum((Decimal(line.get("qty") or 0) * Decimal(line.get("unit_price") or 0) for line in lines), Decimal(0))
    if gross <= 0:
        return Decimal(0)
    given = sum((Decimal(line.get("discount") or 0) for line in lines), Decimal(0)) + Decimal(discount or 0)
    return (given * 100 / gross).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def shown(value):
    """"12,5" for a buyer-facing or person-facing message (never "12.50")."""
    return f"{Decimal(value).normalize():f}".replace(".", ",")


def check(store, actor, lines, discount=0, *, before=None):
    """Refuse a discount above the company's limit unless ``actor`` may give it. Returns the percent when it went
    above the limit with that say-so (to log), else None. ``before``: the percent the invoice already had (an edit)."""
    limit = store.max_invoice_discount_pct
    if limit is None:
        return None
    given = percent(lines, discount)
    if given <= limit or (before is not None and given <= before):
        return None
    if actor is not None and can(actor, store, PERMISSION):
        return given
    raise InvoiceError(f"Diskon {shown(given)}% melebihi batas diskon invoice {shown(limit)}%. Kurangi diskonnya, "
        "atau minta admin atau manajer yang menyimpan invoice ini.")


def log_override(store, actor, invoice, given):
    audit_log(store, actor, "invoice.discount_override", invoice, discount_percent=shown(given),
        limit_percent=shown(store.max_invoice_discount_pct))


def set_limit(store, value, *, actor):
    """Save the limit typed as "15" or "12,5" (empty = no limit). Raises ``ValueError``."""
    text = str(value or "").strip().replace("%", "").replace(",", ".")
    if not text:
        limit = None
    else:
        try:
            limit = Decimal(text)
        except ArithmeticError:
            raise ValueError("Batas diskon tidak terbaca.") from None
        if not Decimal(0) <= limit <= Decimal(100):
            raise ValueError("Batas diskon harus antara 0 dan 100%.")
        limit = limit.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    store.max_invoice_discount_pct = limit
    store.save(update_fields=["max_invoice_discount_pct"])
    audit_log(store, actor, "store.discount_limit_set", store, limit=shown(limit) if limit is not None else "-")
    return limit
