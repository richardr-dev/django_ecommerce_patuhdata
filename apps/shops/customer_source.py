"""Where a customer came from ("Sumber" on the Pelanggan pages). Every place that makes a customer writes
``Customer.source`` (and a note: the file name, the marketplace store). Customers from before 2026-12-29 have none:
what the card itself proves is shown (a marketplace buyer; a PLG- number, which only Impor pelanggan gives out),
and everything else says so plainly instead of guessing."""
from django.db.models import Q

from .models import Customer

UNKNOWN = "unknown"
UNKNOWN_LABEL = "Belum tercatat"
LABELS = dict(Customer.SOURCE_CHOICES)
CHOICES = [*Customer.SOURCE_CHOICES, (UNKNOWN, UNKNOWN_LABEL)]
_OLD_IMPORT = Q(source="", channel_buyer__isnull=True, customer_code__startswith="PLG-")
_OLD_MARKETPLACE = Q(source="", channel_buyer__isnull=False)


def source_of(customer):
    if customer.source:
        return customer.source
    if customer.channel_buyer_id:
        return Customer.SOURCE_MARKETPLACE
    return Customer.SOURCE_IMPORT if customer.customer_code.startswith("PLG-") else UNKNOWN


def origin(customer):
    """``{"code", "label", "note"}`` for one customer (select ``channel_buyer`` with it)."""
    code = source_of(customer)
    note = customer.source_note
    if not note and code == Customer.SOURCE_MARKETPLACE and customer.channel_buyer_id:
        note = customer.channel_buyer.get_platform_display()
    return {"code": code, "label": LABELS.get(code, UNKNOWN_LABEL), "note": note}


def in_source(code):
    """The filter that finds exactly the customers ``source_of`` gives this code."""
    if code == UNKNOWN:
        return Q(source="") & ~_OLD_IMPORT & ~_OLD_MARKETPLACE
    found = Q(source=code)
    if code == Customer.SOURCE_IMPORT:
        found |= _OLD_IMPORT
    if code == Customer.SOURCE_MARKETPLACE:
        found |= _OLD_MARKETPLACE
    return found


def for_order(order):
    """Source fields for a customer made from an order."""
    if order.channel == "pos":
        return {"source": Customer.SOURCE_POS}
    return {"source": Customer.SOURCE_ORDER, "source_note": order.SOLD_ON.get(order.channel, order.channel)[:160]}
