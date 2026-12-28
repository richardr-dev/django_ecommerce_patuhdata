"""What a mitra pays: its own price list first, then the general mitra price, then retail.

A mitra (a reseller) is a ConsignmentPartner. Its prices live in PartnerProductPrice (the
"Harga mitra" editor on a product). Billing a mitra, in a settlement or on an invoice, must read
them from here, so a price is changed in one place."""
from django.db import transaction

from .models import PartnerProductPrice

OWN, GENERAL = "khusus", "umum"


class PriceError(ValueError):
    pass


def partner_price(partner, product, variant=None):
    """The price for ``partner``, or None when the mitra has no special price (use retail)."""
    return agreed(partner, product, variant)[0]


def agreed(partner, product, variant=None):
    """``(price, from)``: this mitra's own price ("khusus"), else the size's or product's Harga mitra ("umum"), else
    ``(None, "")``."""
    if partner is None or product is None:
        return None, ""
    own = PartnerProductPrice.objects.filter(partner=partner, product=product).values_list(
        "price", flat=True).first()
    if own is not None:
        return own, OWN
    general = variant.ab_shop_price if variant is not None and variant.ab_shop_price is not None else product.ab_shop_price
    return (general, GENERAL) if general is not None else (None, "")


def on_the_day(partner, product, variant=None):
    """The OrderItem fields a sale to ``partner`` keeps: the prices per base unit as they are now."""
    if partner is None:
        return {}
    price, source = agreed(partner, product, variant)
    return {"list_price": variant.effective_price if variant is not None else product.price,
        "agreed_price": price, "agreed_from": source}


@transaction.atomic
def set_price(partner, product, price, *, actor=None, notes=None):
    """Set (or with None remove) this mitra's own price of a product. The change is kept in the audit log with the old
    and new price. Returns True when something changed. Invoices already made keep their own price."""
    from apps.shops.audit import log
    if product.store_id != partner.store_id:
        raise PriceError("Produk bukan milik perusahaan ini.")
    if price is not None and not 0 < price < 10**12:
        raise PriceError(f"Harga {product.name} harus lebih dari 0.")
    row = PartnerProductPrice.objects.select_for_update().filter(partner=partner, product=product).first()
    old = row.price if row else None
    if price is None:
        if row:
            row.delete()
    elif row is None:
        PartnerProductPrice.objects.create(partner=partner, product=product, price=price, notes=(notes or "")[:200])
    elif row.price != price or (notes is not None and row.notes != notes[:200]):
        row.price, row.notes = price, row.notes if notes is None else notes[:200]
        row.save(update_fields=["price", "notes"])
    if old == price:
        return False
    log(partner.store, actor, "settlement.price_changed", partner, product=product.name, sku=product.sku,
        product_id=product.pk, old="" if old is None else f"{old:.0f}", new="" if price is None else f"{price:.0f}")
    return True


def price_list(store, partner):
    """``{product id: price}`` for one mitra, for the invoice form."""
    prices = {}
    if partner is None:
        return prices
    for product_id, price in PartnerProductPrice.objects.filter(partner=partner,
            partner__store=store).values_list("product_id", "price"):
        prices[product_id] = price
    return prices
